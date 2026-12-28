"""FanSyncClient against a local fake of the FanSync cloud."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from open_fansync import (
    AuthFailed,
    CertificateError,
    DeviceAck,
    DeviceChangeEvent,
    FanSyncClient,
    FanSyncConnectionError,
    FanSyncError,
    RequestFailed,
    TimedOutException,
    WebsocketAlreadyConnectedException,
    WebsocketAuthException,
)

from .fake_cloud import DEVICE, EMAIL, PASSWORD, FakeCloud


@pytest.fixture(autouse=True)
def no_login_retry_delay(monkeypatch):
    monkeypatch.setattr("open_fansync.client.LOGIN_RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


@pytest.fixture
async def base_url(cloud: FakeCloud):
    server = TestServer(cloud.app())
    await server.start_server()
    yield str(server.make_url("")).rstrip("/")
    await server.close()


@pytest.fixture
async def client(base_url: str):
    client = FanSyncClient(EMAIL, PASSWORD, base_url=base_url, timeout=1)
    await client.login()
    yield client
    await client.close()


async def wait_for(condition, timeout: float = 1.0) -> None:
    async def _poll():
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout)


# Login


async def test_login_sends_token_over_websocket(client: FanSyncClient, cloud: FakeCloud):
    assert client.connected
    assert cloud.received[0] == {"id": 1, "request": "login", "data": {"token": "fake-token"}}


async def test_wrong_password(base_url: str):
    client = FanSyncClient(EMAIL, "wrong", base_url=base_url, timeout=1)
    with pytest.raises(AuthFailed):
        await client.login()
    assert not client.connected
    await client.close()


async def test_websocket_login_rejected(base_url: str, cloud: FakeCloud):
    cloud.accept_ws_login = False
    client = FanSyncClient(EMAIL, PASSWORD, base_url=base_url, timeout=1)
    with pytest.raises(WebsocketAuthException):
        await client.login()
    assert not client.connected


async def test_errors_share_a_base_class():
    """Everything the library raises can be caught as FanSyncError, not BaseException tricks."""
    for error in (AuthFailed, FanSyncConnectionError, TimedOutException, RequestFailed):
        assert issubclass(error, FanSyncError)
        assert issubclass(error, Exception)


async def test_login_twice_is_an_error(client: FanSyncClient):
    with pytest.raises(WebsocketAlreadyConnectedException):
        await client.login()


async def test_unreachable_cloud():
    client = FanSyncClient(EMAIL, PASSWORD, base_url="http://127.0.0.1:9", timeout=1)
    with pytest.raises(FanSyncConnectionError):
        await client.login()
    await client.close()


async def test_context_manager_closes(base_url: str):
    async with FanSyncClient(EMAIL, PASSWORD, base_url=base_url, timeout=1) as client:
        assert client.connected
    assert not client.connected


async def test_shared_session_is_left_open(base_url: str):
    """A session passed in (Home Assistant's) belongs to the caller."""
    async with aiohttp.ClientSession() as session:
        client = FanSyncClient(EMAIL, PASSWORD, session, base_url=base_url, timeout=1)
        await client.login()
        await client.close()
        assert not session.closed


# Requests


async def test_list_and_get_devices(client: FanSyncClient, cloud: FakeCloud):
    devices = await client.list_devices()
    assert [d.device for d in devices.data] == [DEVICE]

    device = await client.get_device(DEVICE)
    assert device.data.status == cloud.status
    assert cloud.find(cloud.received, "lst_device") == {"id": 2, "request": "lst_device"}


async def test_set_device_sends_integers(client: FanSyncClient, cloud: FakeCloud):
    assert await client.set_device(DEVICE, {"H00": 0, "H02": "40"})
    assert cloud.find(cloud.received, "set")["data"] == {"H00": 0, "H02": 40}
    assert cloud.status["H02"] == 40


async def test_set_device_rejects_non_numbers(client: FanSyncClient, cloud: FakeCloud):
    with pytest.raises(ValueError):
        await client.set_device(DEVICE, {"H00": "on"})
    assert cloud.find(cloud.received, "set") is None


async def test_wait_for_device_acknowledgement(client: FanSyncClient):
    assert await client.set_device(DEVICE, {"H0B": 1}, wait_for_device=True) is True


async def test_missing_device_acknowledgement(client: FanSyncClient, cloud: FakeCloud):
    cloud.device_acks = False
    assert await client.set_device(DEVICE, {"H0B": 1}, wait_for_device=True) is False


async def test_ack_subscription(client: FanSyncClient):
    acks: list[DeviceAck] = []
    client.subscribe_acks(acks.append)
    await client.set_device(DEVICE, {"H0B": 1, "H0C": "40"})
    await wait_for(lambda: acks)
    assert acks == [DeviceAck(device=DEVICE, request_id=acks[0].request_id, values={"H0B": 1, "H0C": 40}, ok=True)]


async def test_concurrent_requests_get_their_own_responses(client: FanSyncClient):
    devices, device, _ = await asyncio.gather(
        client.list_devices(), client.get_device(DEVICE), client.set_device(DEVICE, {"H00": 1})
    )
    assert devices.data[0].device == DEVICE
    assert device.data.device == DEVICE


async def test_event_before_response_is_not_taken_as_the_reply(
    client: FanSyncClient, cloud: FakeCloud
):
    cloud.event_before_get = True
    events = []
    client.subscribe(events.append)
    device = await client.get_device(DEVICE)
    assert device.data.device == DEVICE
    assert len(events) == 1


async def test_error_response(client: FanSyncClient, cloud: FakeCloud):
    from open_fansync.models import Request

    with pytest.raises(RequestFailed):
        await client._request(Request(id=99, request="rem_user"))


async def test_timeout(client: FanSyncClient, cloud: FakeCloud):
    cloud.silent_requests.add("get")
    with pytest.raises(TimedOutException):
        await client.get_device(DEVICE)
    # The connection is still usable afterwards.
    assert (await client.list_devices()).data


async def test_provision_token(client: FanSyncClient):
    response = await client.provision_token()
    assert response.data.expires_in == 2592000


async def test_info_model_needs_no_login(base_url: str):
    async with aiohttp.ClientSession() as session:
        client = FanSyncClient(EMAIL, "not used", session, base_url=base_url)
        info_model = await client.fetch_info_model()
    assert "FAN-FDR1L2" in info_model


# Push


async def test_set_pushes_device_change(client: FanSyncClient):
    events: list[DeviceChangeEvent] = []
    client.subscribe(events.append)
    await client.set_device(DEVICE, {"H02": 55})
    await wait_for(lambda: events)
    assert events[0].data.device == DEVICE
    assert events[0].data.changes.status["H02"] == 55


async def test_string_values_would_never_take_effect(client: FanSyncClient, cloud: FakeCloud):
    """Regression: the cloud acknowledges string values but nothing happens."""
    from open_fansync.models import Request

    class StringSet(Request):
        request: str = "set"
        device: str
        data: dict

    events = []
    client.subscribe(events.append)
    await client._request(StringSet(id=50, device=DEVICE, data={"H02": "55"}))
    await asyncio.sleep(0.05)
    assert cloud.status["H02"] != 55
    assert events == []


async def test_async_subscriber_and_unsubscribe(client: FanSyncClient, cloud: FakeCloud):
    seen = []

    async def on_event(event: DeviceChangeEvent) -> None:
        seen.append(event.data.changes.status["H00"])

    unsubscribe = client.subscribe(on_event)
    await cloud.push()
    await wait_for(lambda: seen)
    unsubscribe()
    await cloud.push()
    await asyncio.sleep(0.05)
    assert len(seen) == 1


async def test_failing_subscriber_does_not_stop_others(client: FanSyncClient, cloud: FakeCloud):
    seen = []
    client.subscribe(lambda event: 1 / 0)
    client.subscribe(seen.append)
    await cloud.push()
    await wait_for(lambda: seen)
    assert (await client.list_devices()).data


async def test_raw_subscription_sees_everything(client: FanSyncClient):
    raw = []
    client.subscribe_raw(raw.append)
    await client.set_device(DEVICE, {"H00": 1}, wait_for_device=True)
    await wait_for(lambda: any("event" in m for m in raw))
    responses = [m for m in raw if m.get("response") == "set"]
    assert len(responses) == 2  # cloud and device acknowledgements


async def test_alternate_push_shape(client: FanSyncClient, cloud: FakeCloud):
    """Pushes carrying data.status directly are also delivered."""
    events = []
    client.subscribe(events.append)
    await cloud.sockets[0].send_json({"data": {"device": DEVICE, "status": {"H00": 0}}})
    await wait_for(lambda: events)
    assert events[0].data.changes.status == {"H00": 0}


# Disconnects


async def test_disconnect_fails_waiting_requests_and_notifies(
    client: FanSyncClient, cloud: FakeCloud
):
    disconnected = asyncio.Event()
    client.on_disconnect(disconnected.set)
    cloud.silent_requests.add("get")
    pending = asyncio.ensure_future(client.get_device(DEVICE))
    await asyncio.sleep(0.05)
    await cloud.drop_connections()

    with pytest.raises(FanSyncConnectionError):
        await pending
    await asyncio.wait_for(disconnected.wait(), 1)
    assert not client.connected

    with pytest.raises(FanSyncConnectionError):
        await client.list_devices()


async def test_relogin_after_disconnect(client: FanSyncClient, cloud: FakeCloud):
    await cloud.drop_connections()
    await wait_for(lambda: not client.connected)
    await client.login()
    assert (await client.list_devices()).data
    assert cloud.http_logins == 2


async def test_close_is_not_reported_as_disconnect(base_url: str):
    client = FanSyncClient(EMAIL, PASSWORD, base_url=base_url, timeout=1)
    calls = []
    client.on_disconnect(lambda: calls.append(1))
    await client.login()
    await client.close()
    assert calls == []


# Certificates


@pytest.fixture
async def tls_base_url(cloud: FakeCloud, tmp_path):
    """The fake cloud over HTTPS with a self-signed certificate no CA trusts."""
    import shutil
    import ssl
    import subprocess

    if shutil.which("openssl") is None:
        pytest.skip("openssl is needed to make a test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    server = TestServer(cloud.app(), scheme="https")
    await server.start_server(ssl=context)
    yield f"https://127.0.0.1:{server.port}"
    await server.close()


async def test_bad_certificate_is_reported(tls_base_url: str):
    client = FanSyncClient(EMAIL, PASSWORD, base_url=tls_base_url, timeout=2)
    try:
        with pytest.raises(CertificateError):
            await client.login()
        with pytest.raises(CertificateError):
            await client.fetch_info_model()
    finally:
        await client.close()


async def test_verify_ssl_off_connects_anyway(tls_base_url: str, cloud: FakeCloud):
    client = FanSyncClient(
        EMAIL, PASSWORD, base_url=tls_base_url, timeout=2, verify_ssl=False
    )
    try:
        await client.login()
        assert client.connected
        assert await client.set_device(DEVICE, {"H00": 1}, wait_for_device=True)
    finally:
        await client.close()


async def test_verify_ssl_off_with_shared_session(tls_base_url: str):
    """verify_ssl=False also applies to a session the caller passes in."""
    async with aiohttp.ClientSession() as session:
        client = FanSyncClient(
            EMAIL, PASSWORD, session, base_url=tls_base_url, timeout=2, verify_ssl=False
        )
        await client.login()
        assert client.connected
        await client.close()
        assert not session.closed



# Login retries


async def test_login_retries_after_a_silent_login(base_url: str, cloud: FakeCloud):
    """A websocket login that goes unanswered once is tried again."""
    cloud.skip_requests["login"] = 1
    client = FanSyncClient(EMAIL, PASSWORD, base_url=base_url, timeout=0.5)
    try:
        await client.login()
        assert client.connected
        assert [r["request"] for r in cloud.received].count("login") == 2
    finally:
        await client.close()


async def test_login_gives_up_after_its_attempts(base_url: str, cloud: FakeCloud):
    cloud.silent_requests.add("login")
    client = FanSyncClient(
        EMAIL, PASSWORD, base_url=base_url, timeout=0.2, login_attempts=2
    )
    with pytest.raises(TimedOutException):
        await client.login()
    assert [r["request"] for r in cloud.received].count("login") == 2
    await client.close()


async def test_wrong_password_is_not_retried(base_url: str, cloud: FakeCloud):
    client = FanSyncClient(EMAIL, "wrong", base_url=base_url, timeout=1)
    with pytest.raises(AuthFailed):
        await client.login()
    assert cloud.http_logins == 1
    await client.close()
