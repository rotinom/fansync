"""Networking behaviour of FanSyncClient against the fake cloud.

These cover the connection scenarios other FanSync clients have had trouble
with in the field: slow or silent logins, dropped and half-closed sockets,
stray frames, greetings before login, malformed replies, and retries.
"""

from __future__ import annotations

import asyncio

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from open_fansync import (
    AuthFailed,
    NotConnected,
    ReconnectPolicy,
    DeviceAck,
    DeviceChangeEvent,
    FanSyncClient,
    FanSyncConnectionError,
    InvalidResponse,
    RequestFailed,
    TimedOutException,
    WebsocketAuthException,
)
import open_fansync.client as client_module

from .fake_cloud import DEVICE, EMAIL, PASSWORD, FakeCloud


@pytest.fixture(autouse=True)
def no_login_retry_delay(monkeypatch):
    monkeypatch.setattr(client_module, "LOGIN_RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


@pytest.fixture
async def base_url(cloud: FakeCloud):
    server = TestServer(cloud.app())
    await server.start_server()
    yield str(server.make_url("")).rstrip("/")
    await server.close()


def make_client(base_url: str, **kwargs) -> FanSyncClient:
    kwargs.setdefault("timeout", 0.5)
    return FanSyncClient(EMAIL, PASSWORD, base_url=base_url, **kwargs)


@pytest.fixture
async def client(base_url: str):
    client = make_client(base_url)
    await client.login()
    yield client
    await client.close()


async def settle(condition, timeout: float = 1.0) -> None:
    async def _poll():
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout)


# HTTP login


async def test_http_login_that_never_answers_times_out(base_url: str, cloud: FakeCloud):
    """A stalled login fails within the client's timeout instead of hanging."""
    cloud.http_delay = 5
    client = make_client(base_url, timeout=0.2, login_attempts=1)
    with pytest.raises(TimedOutException):
        await asyncio.wait_for(client.login(), 2)
    await client.close()


@pytest.mark.parametrize("status", [401, 403])
async def test_refused_login_is_an_auth_failure(base_url: str, cloud: FakeCloud, status):
    cloud.http_status = status
    client = make_client(base_url)
    with pytest.raises(AuthFailed):
        await client.login()
    assert cloud.http_logins == 1  # not retried
    await client.close()


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_server_error_is_not_an_auth_failure(base_url: str, cloud: FakeCloud, status):
    """A cloud outage must not be mistaken for a wrong password."""
    cloud.http_status = status
    client = make_client(base_url, login_attempts=2)
    with pytest.raises(FanSyncConnectionError) as info:
        await client.login()
    assert not isinstance(info.value, AuthFailed)
    assert cloud.http_logins == 2  # retried like any network failure
    await client.close()


async def test_every_login_fetches_a_fresh_token(base_url: str, cloud: FakeCloud):
    """Logging in again after a drop authenticates again, never reusing a stale token."""
    client = make_client(base_url)
    await client.login()
    await cloud.drop_connections()
    await settle(lambda: not client.connected)
    await client.login()
    assert cloud.http_logins == 2
    assert [m["request"] for m in cloud.received].count("login") == 2
    await client.close()


# Login retries


async def test_login_retry_backs_off(base_url: str, cloud: FakeCloud, monkeypatch):
    """Each retry waits longer than the one before."""
    waits: list[float] = []

    async def record(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(client_module, "LOGIN_RETRY_DELAY", 1.0)
    monkeypatch.setattr(client_module, "_sleep", record)
    cloud.silent_requests.add("login")
    client = make_client(base_url, timeout=0.1, login_attempts=3)
    with pytest.raises(TimedOutException):
        await client.login()
    assert waits == [1.0, 2.0]
    await client.close()


async def test_unreachable_cloud_fails_after_all_attempts(monkeypatch):
    attempts = 0
    original = FanSyncClient._login_once

    async def counting(self):
        nonlocal attempts
        attempts += 1
        await original(self)

    monkeypatch.setattr(FanSyncClient, "_login_once", counting)
    client = make_client("http://127.0.0.1:9", login_attempts=3)
    with pytest.raises(FanSyncConnectionError):
        await client.login()
    assert attempts == 3
    await client.close()


async def test_rejected_websocket_login_is_not_retried(base_url: str, cloud: FakeCloud):
    cloud.accept_ws_login = False
    client = make_client(base_url)
    with pytest.raises(WebsocketAuthException):
        await client.login()
    assert [m["request"] for m in cloud.received].count("login") == 1
    await client.close()


# Sockets left behind by failed logins


async def test_rejected_login_closes_its_socket(base_url: str, cloud: FakeCloud):
    cloud.accept_ws_login = False
    client = make_client(base_url)
    with pytest.raises(WebsocketAuthException):
        await client.login()
    await settle(lambda: not cloud.sockets)
    assert not client.connected
    await client.close()


async def test_login_that_times_out_closes_its_socket(base_url: str, cloud: FakeCloud):
    cloud.silent_requests.add("login")
    client = make_client(base_url, timeout=0.2, login_attempts=1)
    with pytest.raises(TimedOutException):
        await client.login()
    await settle(lambda: not cloud.sockets)
    await client.close()


async def test_retried_logins_leave_one_socket(base_url: str, cloud: FakeCloud):
    cloud.skip_requests["login"] = 2
    client = make_client(base_url, timeout=0.2, login_attempts=3)
    await client.login()
    await settle(lambda: len(cloud.sockets) == 1)
    assert client.connected
    await client.close()


async def test_close_error_does_not_hide_the_login_error(
    base_url: str, cloud: FakeCloud, monkeypatch
):
    async def broken_close(self, *args, **kwargs):
        raise RuntimeError("close failed")

    cloud.accept_ws_login = False
    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, "close", broken_close)
    client = make_client(base_url)
    with pytest.raises(WebsocketAuthException):
        await client.login()
    monkeypatch.undo()
    await client.close()


# Closing


async def test_close_survives_a_failing_socket_close(client: FanSyncClient, monkeypatch):
    async def broken_close(self, *args, **kwargs):
        raise ConnectionResetError("gone")

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, "close", broken_close)
    await client.close()
    assert not client.connected
    assert client._reader is None  # noqa: SLF001


async def test_close_stops_the_reader(client: FanSyncClient):
    reader = client._reader  # noqa: SLF001
    assert reader is not None and not reader.done()
    await client.close()
    assert reader.done()


async def test_close_twice_is_harmless(client: FanSyncClient):
    await client.close()
    await client.close()


# Requests and replies


async def test_request_on_a_closed_socket_fails_at_once(
    client: FanSyncClient, cloud: FakeCloud
):
    await cloud.drop_connections()
    await settle(lambda: not client.connected)
    with pytest.raises(FanSyncConnectionError):
        await asyncio.wait_for(client.get_device(DEVICE), 0.2)


async def test_late_reply_after_a_timeout_is_harmless(
    client: FanSyncClient, cloud: FakeCloud
):
    """A reply that arrives after its request gave up is not given to the next one."""
    cloud.get_delay = 0.7  # longer than the client's 0.5 s timeout
    with pytest.raises(TimedOutException):
        await client.get_device(DEVICE)
    cloud.get_delay = 0
    cloud.status["H02"] = 77
    # The first reply (old status) arrives while this request waits.
    got = await client.get_device(DEVICE)
    assert got.data.status["H02"] == 77
    received = [m for m in cloud.received if m["request"] == "get"]
    assert len(received) == 2


async def test_malformed_get_reply_is_a_clean_error(
    client: FanSyncClient, cloud: FakeCloud
):
    """An offline device's bare reply raises a library error, never a raw parse error."""
    cloud.get_data = {}
    with pytest.raises(InvalidResponse) as info:
        await client.get_device(DEVICE)
    assert isinstance(info.value, RequestFailed)
    assert info.value.response["response"] == "get"


async def test_valid_get_reply_returns_the_status(client: FanSyncClient, cloud: FakeCloud):
    got = await client.get_device(DEVICE)
    assert got.data.status == cloud.status


async def test_stray_frames_are_ignored(client: FanSyncClient, cloud: FakeCloud):
    """Junk, binary frames, unknown events and replies to nobody change nothing."""
    events: list = []
    acks: list = []
    client.subscribe(events.append)
    client.subscribe_acks(acks.append)
    cloud.junk_before_reply = [
        "not json",
        b"\x00\x01",
        {"event": "something_else", "data": {}},
        {"status": "ok", "response": "get", "id": 99999},
        {"status": "ok", "response": "set", "id": 99998},
        [1, 2, 3],
    ]
    got = await client.get_device(DEVICE)
    assert got.data.device == DEVICE
    assert events == [] and acks == []
    assert client.connected


async def test_idle_connection_stays_up(base_url: str, cloud: FakeCloud):
    """Quiet periods longer than the request timeout are not errors."""
    client = make_client(base_url, timeout=0.1)
    await client.login()
    await asyncio.sleep(0.4)
    assert client.connected
    assert (await client.get_device(DEVICE)).data.device == DEVICE
    await client.close()


async def test_greeting_before_login(base_url: str, cloud: FakeCloud):
    """A message the cloud sends on connect does not disturb the login."""
    cloud.greeting = {"event": "welcome", "data": {"server": "fake"}}
    events: list = []
    client = make_client(base_url)
    client.subscribe(events.append)
    await client.login()
    assert client.connected
    assert events == []
    await client.close()


# Acknowledgements and pushes


async def test_each_set_reports_once(client: FanSyncClient):
    """One set gives one acknowledgement and one change event, never duplicates."""
    events: list[DeviceChangeEvent] = []
    acks: list[DeviceAck] = []
    client.subscribe(events.append)
    client.subscribe_acks(acks.append)
    await client.set_device(DEVICE, {"H02": 40})
    await settle(lambda: events and acks)
    await asyncio.sleep(0.05)
    assert len(acks) == 1 and len(events) == 1
    assert events[0].data.changes.status["H02"] == 40


async def test_ack_without_status_is_not_a_change(client: FanSyncClient, cloud: FakeCloud):
    events: list = []
    acks: list = []
    client.subscribe(events.append)
    client.subscribe_acks(acks.append)
    cloud.device_acks = True
    # Answer the set with acknowledgements only, no device_change.
    original = cloud._event  # noqa: SLF001
    cloud._event = lambda: {"event": "noise"}  # noqa: SLF001
    try:
        await client.set_device(DEVICE, {"H02": 40})
        await settle(lambda: acks)
        await asyncio.sleep(0.05)
    finally:
        cloud._event = original  # noqa: SLF001
    assert events == []


async def test_ack_with_status_is_a_change(client: FanSyncClient, cloud: FakeCloud):
    """A device acknowledgement that carries status reports it for that device."""
    cloud.ack_with_status = True
    events: list[DeviceChangeEvent] = []
    client.subscribe(events.append)
    await client.set_device(DEVICE, {"H02": 55})
    await settle(lambda: events)
    assert events[0].data.device == DEVICE
    assert events[0].data.changes.status["H02"] == 55


async def test_subscriptions_survive_a_relogin(client: FanSyncClient, cloud: FakeCloud):
    events: list = []
    client.subscribe(events.append)
    await cloud.drop_connections()
    await settle(lambda: not client.connected)
    await client.login()
    await cloud.push()
    await settle(lambda: events)
    assert events[0].data.device == DEVICE



# Login replies and device replies the client must survive


async def test_unreadable_login_reply_is_an_outage(base_url: str, cloud: FakeCloud):
    """A maintenance page in place of the login reply is retried, not a crash."""
    cloud.http_body = "<html>Down for maintenance</html>"
    client = make_client(base_url, login_attempts=2)
    with pytest.raises(FanSyncConnectionError) as info:
        await client.login()
    assert not isinstance(info.value, AuthFailed)
    assert cloud.http_logins == 2
    await client.close()


@pytest.mark.parametrize("body", ["{}", "[]", '{"token": 5}'])
async def test_login_reply_in_unknown_shape(base_url: str, cloud: FakeCloud, body: str):
    cloud.http_body = body
    client = make_client(base_url, login_attempts=1)
    with pytest.raises(FanSyncConnectionError):
        await client.login()
    await client.close()


async def test_refused_websocket_upgrade_is_retried(base_url: str, cloud: FakeCloud):
    cloud.phone_status = 502
    client = make_client(base_url, login_attempts=3)
    with pytest.raises(FanSyncConnectionError) as info:
        await client.login()
    assert not isinstance(info.value, AuthFailed)
    assert cloud.http_logins == 3
    await client.close()


@pytest.mark.parametrize(
    "data",
    [
        {"status": {"H00": 1}, "device": DEVICE},
        {"status": {"H00": 1}, "device": DEVICE, "profile": {}},
        {"status": {"H00": 1}, "device": DEVICE, "profile": {"module": {"x": 1}}},
    ],
)
async def test_get_without_full_profile_still_gives_status(
    client: FanSyncClient, cloud: FakeCloud, data
):
    """An offline device may answer without its profile; its status still counts."""
    cloud.get_data = data
    got = await client.get_device(DEVICE)
    assert got.data.status == {"H00": 1}


async def test_send_failure_is_a_connection_error(client: FanSyncClient, monkeypatch):
    async def broken_send(self, *args, **kwargs):
        raise OSError("network unreachable")

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, "send_str", broken_send)
    with pytest.raises(FanSyncConnectionError):
        await client.get_device(DEVICE)
    assert client._waiting == {}  # noqa: SLF001


async def test_close_really_closes_the_socket(client: FanSyncClient, cloud: FakeCloud):
    assert len(cloud.sockets) == 1
    await client.close()
    await settle(lambda: not cloud.sockets)


async def test_dead_connection_is_detected(base_url: str, cloud: FakeCloud):
    """A cloud that stops answering pings is treated as a drop."""
    cloud.autoping = False
    dropped = asyncio.Event()
    client = make_client(base_url, heartbeat=0.1)
    client.on_disconnect(dropped.set)
    await client.login()
    await asyncio.wait_for(dropped.wait(), 2)
    assert not client.connected
    await client.close()


# Automatic reconnecting

QUICK = ReconnectPolicy(first=0.01, fast_max=0.05, fast_period=60, slow=0.05, jitter=0)


def test_policy_backs_off_then_settles():
    policy = ReconnectPolicy(jitter=0)
    assert [policy.delay(n, 0) for n in range(7)] == [1, 2, 4, 8, 16, 30, 30]
    assert policy.delay(3, 179) == 8
    assert policy.delay(3, 180) == 60
    assert policy.delay(50, 3600) == 60


def test_policy_jitter_stays_in_bounds():
    policy = ReconnectPolicy(jitter=0.1)
    delays = [policy.delay(0, 0) for _ in range(200)]
    assert all(0.9 <= d <= 1.1 for d in delays)
    assert len(set(delays)) > 1


async def test_no_reconnect_unless_asked(client: FanSyncClient, cloud: FakeCloud):
    await cloud.drop_connections()
    await settle(lambda: not client.connected)
    await asyncio.sleep(0.2)
    assert not client.connected
    assert cloud.http_logins == 1


async def test_reconnects_after_a_drop(base_url: str, cloud: FakeCloud):
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    events: list = []
    disconnects: list = []
    reconnects: list = []
    client.subscribe(events.append)
    client.on_disconnect(lambda: disconnects.append(1))
    client.on_reconnect(lambda: reconnects.append(1))
    await client.login()

    await cloud.drop_connections()
    await settle(lambda: reconnects)
    assert client.connected and disconnects == [1]
    await cloud.push()
    await settle(lambda: events)
    await client.close()


async def test_requests_fail_fast_while_reconnecting(base_url: str, cloud: FakeCloud):
    """Commands during an outage fail at once instead of each logging in."""
    # A first retry far in the future, so any login seen here came from a request.
    slow = ReconnectPolicy(first=60, jitter=0)
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=slow)
    await client.login()
    await cloud.drop_connections()
    await settle(lambda: not client.connected)
    for _ in range(5):
        with pytest.raises(NotConnected):
            await asyncio.wait_for(client.set_device(DEVICE, {"H00": 0}), 0.05)
    assert cloud.http_logins == 1
    await client.close()


async def test_keeps_trying_through_an_outage(base_url: str, cloud: FakeCloud):
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    errors: list[Exception] = []
    reconnects: list = []
    client.on_reconnect_error(errors.append)
    client.on_reconnect(lambda: reconnects.append(1))
    await client.login()

    cloud.phone_status = 503
    await cloud.drop_connections()
    await settle(lambda: len(errors) >= 3)
    assert not reconnects
    cloud.phone_status = None
    await settle(lambda: reconnects)
    assert client.connected
    assert all(isinstance(e, FanSyncConnectionError) for e in errors)
    await client.close()


async def test_rejected_websocket_login_keeps_retrying(base_url: str, cloud: FakeCloud):
    """Right after the password was accepted, a websocket refusal is a glitch."""
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    errors: list[Exception] = []
    client.on_reconnect_error(errors.append)
    await client.login()
    cloud.accept_ws_login = False
    await cloud.drop_connections()
    await settle(lambda: len(errors) >= 2)
    assert all(isinstance(e, WebsocketAuthException) for e in errors)
    cloud.accept_ws_login = True
    await settle(lambda: client.connected)
    await client.close()


async def test_wrong_password_stops_reconnecting(base_url: str, cloud: FakeCloud):
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    errors: list[Exception] = []
    client.on_reconnect_error(errors.append)
    await client.login()
    cloud.http_status = 401
    await cloud.drop_connections()
    await settle(lambda: errors)
    await asyncio.sleep(0.2)
    assert len(errors) == 1 and isinstance(errors[0], AuthFailed)
    assert cloud.http_logins == 2
    await client.close()


async def test_close_stops_reconnecting(base_url: str, cloud: FakeCloud):
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    await client.login()
    cloud.phone_status = 503
    await cloud.drop_connections()
    await settle(lambda: cloud.http_logins >= 3)
    await client.close()
    logins = cloud.http_logins
    await asyncio.sleep(0.2)
    assert cloud.http_logins == logins


async def test_failed_attempts_report_no_extra_disconnects(base_url: str, cloud: FakeCloud):
    """Only the real drop is a disconnect, not every failed attempt."""
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    disconnects: list = []
    client.on_disconnect(lambda: disconnects.append(1))
    await client.login()
    cloud.accept_ws_login = False
    await cloud.drop_connections()
    await settle(lambda: cloud.http_logins >= 4)
    assert disconnects == [1]
    await client.close()


async def test_retried_attempts_leave_no_sockets(base_url: str, cloud: FakeCloud):
    client = make_client(base_url, auto_reconnect=True, reconnect_policy=QUICK)
    await client.login()
    cloud.accept_ws_login = False
    await cloud.drop_connections()
    await settle(lambda: cloud.http_logins >= 4)
    cloud.accept_ws_login = True
    await settle(lambda: client.connected)
    await settle(lambda: len(cloud.sockets) == 1)
    await client.close()
