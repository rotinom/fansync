"""Async client for the Fanimation FanSync cloud.

The FanSync cloud has two parts: an HTTPS API used to log in, and a websocket
(the "phone" channel) used for everything else. Requests and responses on the
websocket carry an id; the cloud also pushes device_change events, without an
id, whenever a device's state changes. A background task reads every message,
hands each response to the request waiting for it, and passes events to
subscribers.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import itertools
import json
import logging
import random
import ssl
from typing import Any, Awaitable, Callable, Dict, Optional, Type, TypeVar, Union

import aiohttp
import certifi
from pydantic import BaseModel, SecretStr, ValidationError

from open_fansync.exceptions import (
    AuthFailed,
    CertificateError,
    FanSyncConnectionError,
    FanSyncError,
    InvalidResponse,
    NotConnected,
    RequestFailed,
    TimedOutException,
    WebsocketAlreadyConnectedException,
    WebsocketAuthException,
)
from open_fansync.models import (
    DeviceChangeEvent,
    GetDeviceRequest,
    GetDeviceResponse,
    ListDevicesRequest,
    ListDevicesResponse,
    LoginRequest,
    LoginResponse,
    ProvisionTokenRequest,
    ProvisionTokenResponse,
    Request,
    SetRequest,
)

_LOGGER = logging.getLogger(__name__)

API_URL = "https://fanimation.apps.exosite.io"
SESSION_PATH = "/api:1/session"
INFO_MODEL_PATH = "/api:1/info-model"
WEBSOCKET_PATH = "/api:1/phone"

DEFAULT_TIMEOUT = 10.0
# Seconds between websocket pings; a connection that stops answering them is
# treated as dropped.
DEFAULT_HEARTBEAT = 30.0

# Seconds to wait before the second login attempt; later attempts wait longer.
LOGIN_RETRY_DELAY = 1.0
_sleep = asyncio.sleep  # replaceable in tests

# How many sent sets to remember while waiting for their device acknowledgement.
_MAX_UNACKED_SETS = 64


@dataclass(frozen=True)
class DeviceAck:
    """A device's own acknowledgement of a set request."""

    device: str
    request_id: int
    values: Dict[str, int]
    ok: bool


@dataclass(frozen=True)
class ReconnectPolicy:
    """When to try again after the connection drops.

    Retries start quickly and double each time, up to fast_max seconds apart,
    for the first fast_period seconds; after that they are slow seconds
    apart, for as long as it takes. Each delay varies by up to jitter (a
    fraction) so many clients do not all retry at the same moment.
    """

    first: float = 1.0
    fast_max: float = 30.0
    fast_period: float = 180.0
    slow: float = 60.0
    jitter: float = 0.1

    def delay(self, attempt: int, elapsed: float) -> float:
        """Return the wait before retry number attempt (0 for the first)."""
        if elapsed >= self.fast_period:
            base = self.slow
        else:
            base = min(self.first * 2**attempt, self.fast_max)
        if self.jitter:
            base *= random.uniform(1 - self.jitter, 1 + self.jitter)
        return base


EventCallback = Callable[[DeviceChangeEvent], Union[None, Awaitable[None]]]
AckCallback = Callable[[DeviceAck], Union[None, Awaitable[None]]]
RawCallback = Callable[[Dict[str, Any]], Union[None, Awaitable[None]]]
DisconnectCallback = Callable[[], Union[None, Awaitable[None]]]
ReconnectErrorCallback = Callable[[Exception], Union[None, Awaitable[None]]]


class FanSyncClient:
    """A logged-in connection to the FanSync cloud.

    Use it as an async context manager, or call login() and close():

        async with FanSyncClient(email, password) as client:
            devices = await client.list_devices()

    Pass an existing aiohttp ClientSession (Home Assistant's, for example) to
    share it; otherwise the client creates its own and closes it in close().

    With auto_reconnect=True, a connection that drops after login() is
    re-established in the background following reconnect_policy, until it
    works or close() is called. Requests made meanwhile fail at once with
    NotConnected rather than each trying to log in. on_reconnect() and
    on_reconnect_error() report progress. A rejected password (HTTP 401/403)
    stops the retries, as retrying cannot fix it.
    """

    def __init__(
        self,
        email: str,
        password: str,
        session: Optional[aiohttp.ClientSession] = None,
        *,
        base_url: str = API_URL,
        timeout: float = DEFAULT_TIMEOUT,
        verify_ssl: bool = True,
        login_attempts: int = 3,
        auto_reconnect: bool = False,
        reconnect_policy: Optional[ReconnectPolicy] = None,
        heartbeat: float = DEFAULT_HEARTBEAT,
    ):
        self._email = email
        self._password = SecretStr(password)
        self._session = session
        self._owns_session = session is None
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        # verify_ssl=False skips certificate checks, for when the cloud's
        # certificate is broken. The connection is still encrypted.
        self._verify_ssl = verify_ssl
        self._ssl: Dict[str, Any] = {} if verify_ssl else {"ssl": False}
        self._login_attempts = max(1, login_attempts)
        self._auto_reconnect = auto_reconnect
        self._policy = reconnect_policy or ReconnectPolicy()
        self._heartbeat = heartbeat
        self._supervisor: Optional[asyncio.Task] = None
        # Set by close(); stops reconnecting.
        self._stopped = False
        self._ids = itertools.count(1)
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._reader: Optional[asyncio.Task] = None
        self._waiting: Dict[int, asyncio.Future] = {}
        # Sets whose device acknowledgement has not arrived: id -> (device, values).
        self._unacked: "OrderedDict[int, tuple]" = OrderedDict()
        # Callers of set_device(wait_for_device=True), by request id.
        self._device_acks: Dict[int, asyncio.Future] = {}
        self._event_callbacks: list = []
        self._ack_callbacks: list = []
        self._raw_callbacks: list = []
        self._disconnect_callbacks: list = []
        self._reconnect_callbacks: list = []
        self._reconnect_error_callbacks: list = []
        # True while the client itself is closing the websocket, so the
        # reader does not report it as a drop.
        self._closing = False

    async def __aenter__(self) -> "FanSyncClient":
        await self.login()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        """Return whether the websocket is open and logged in."""
        return self._ws is not None and not self._ws.closed

    # Connection

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # Use certifi's CA bundle: some Python installs (e.g. python.org
            # builds on macOS) ship without system CA certificates.
            context: Union[ssl.SSLContext, bool] = (
                ssl.create_default_context(cafile=certifi.where())
                if self._verify_ssl
                else False
            )
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=context)
            )
            self._owns_session = True
        return self._session

    async def fetch_token(self) -> LoginResponse:
        """Log in over HTTPS and return the account id and token."""
        url = self._base_url + SESSION_PATH
        try:
            async with self._get_session().post(
                url,
                json={
                    "email": self._email,
                    "password": self._password.get_secret_value(),
                },
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=aiohttp.ClientTimeout(total=self._timeout),
                **self._ssl,
            ) as response:
                if response.status in (400, 401, 403):
                    raise AuthFailed(f"Login rejected ({response.status})")
                if response.status != 200:
                    raise FanSyncConnectionError(f"Login failed ({response.status})")
                try:
                    return LoginResponse(**await response.json(content_type=None))
                except (ValueError, TypeError) as err:
                    # A maintenance page or a reply in an unknown shape: the
                    # cloud is not working normally, so treat it as an outage.
                    raise FanSyncConnectionError(
                        f"Login reply not understood: {err}"
                    ) from err
        except asyncio.TimeoutError as err:
            raise TimedOutException("Login timed out") from err
        except aiohttp.ClientError as err:
            raise _connection_error(err, "Login failed") from err

    async def login(self) -> None:
        """Log in and open the websocket.

        A login that fails on the network is tried again, up to login_attempts
        times in all, as it fails intermittently on some home networks. A
        rejected password or certificate is not retried.
        """
        if self.connected:
            raise WebsocketAlreadyConnectedException()
        self._stopped = False
        await self._stop_supervisor()
        for attempt in range(1, self._login_attempts + 1):
            try:
                await self._login_once()
                return
            except (AuthFailed, CertificateError):
                raise
            except FanSyncConnectionError as err:
                if attempt == self._login_attempts:
                    raise
                _LOGGER.debug("Login attempt %s failed (%s); retrying", attempt, err)
                await _sleep(LOGIN_RETRY_DELAY * attempt)

    async def _login_once(self) -> None:
        self._closing = False
        login = await self.fetch_token()

        url = self._base_url.replace("https://", "wss://", 1).replace(
            "http://", "ws://", 1
        ) + WEBSOCKET_PATH
        try:
            self._ws = await asyncio.wait_for(
                self._get_session().ws_connect(
                    url, heartbeat=self._heartbeat, **self._ssl
                ),
                self._timeout,
            )
        except asyncio.TimeoutError as err:
            raise TimedOutException("Websocket connect timed out") from err
        except aiohttp.ClientError as err:
            raise _connection_error(err, "Websocket connect failed") from err
        self._reader = asyncio.ensure_future(self._read_messages(self._ws))

        try:
            await self._request(
                LoginRequest(id=next(self._ids), data=LoginRequest.Data(token=login.token))
            )
        except RequestFailed as err:
            await self._teardown()
            raise WebsocketAuthException("Websocket login rejected") from err
        except BaseException:
            # Never leave a half-open socket and its reader behind.
            await self._teardown()
            raise
        _LOGGER.debug("Logged in to FanSync")

    async def close(self) -> None:
        """Close the websocket, and the HTTP session if the client created it.

        This also stops any reconnecting.
        """
        self._stopped = True
        await self._stop_supervisor()
        await self._teardown()
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def _teardown(self) -> None:
        """Close the websocket and its reader, failing waiting requests."""
        self._closing = True
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - finish closing whatever happens
                _LOGGER.debug("Error closing the websocket", exc_info=True)
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass
            self._reader = None
        self._fail_waiting(FanSyncConnectionError("Client closed"))

    # Reconnecting

    async def _stop_supervisor(self) -> None:
        task, self._supervisor = self._supervisor, None
        if task is None or task is asyncio.current_task() or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _start_supervisor(self) -> None:
        if self._stopped or (self._supervisor and not self._supervisor.done()):
            return
        self._supervisor = asyncio.ensure_future(self._supervise())

    async def _supervise(self) -> None:
        """Log in again until it works, following the reconnect policy."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        attempt = 0
        while not self._stopped:
            await _sleep(self._policy.delay(attempt, loop.time() - started))
            if self._stopped:
                return
            try:
                await self._login_once()
            except AuthFailed as err:
                await self._report_reconnect_error(err)
                if not isinstance(err, WebsocketAuthException):
                    # The password was refused; retrying cannot fix that.
                    _LOGGER.warning("FanSync rejected the login; not reconnecting")
                    return
            except Exception as err:  # noqa: BLE001 - keep trying whatever went wrong
                _LOGGER.debug("Reconnect attempt %s failed: %s", attempt + 1, err)
                await self._report_reconnect_error(err)
            else:
                _LOGGER.debug("Reconnected to FanSync after %s attempt(s)", attempt + 1)
                for callback in list(self._reconnect_callbacks):
                    try:
                        await _call(callback)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("Error in FanSync reconnect callback")
                return
            attempt += 1

    async def _report_reconnect_error(self, err: Exception) -> None:
        for callback in list(self._reconnect_error_callbacks):
            try:
                await _call(callback, err)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in FanSync reconnect error callback")

    # Messages

    async def _read_messages(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    if message.type == aiohttp.WSMsgType.ERROR:
                        _LOGGER.debug("Websocket error: %s", ws.exception())
                    continue
                try:
                    payload = json.loads(message.data)
                except ValueError:
                    _LOGGER.debug("Ignoring non-JSON message: %.200s", message.data)
                    continue
                if not isinstance(payload, dict):
                    _LOGGER.debug("Ignoring non-object message: %.200s", message.data)
                    continue
                _LOGGER.debug("Received %.300s", message.data)
                await self._dispatch(payload)
        finally:
            if self._ws is ws:
                self._ws = None
            self._fail_waiting(FanSyncConnectionError("Websocket closed"))
            if not self._closing:
                _LOGGER.debug(
                    "FanSync websocket closed (code %s, %s)",
                    ws.close_code,
                    ws.exception(),
                )
                for callback in list(self._disconnect_callbacks):
                    try:
                        await _call(callback)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("Error in FanSync disconnect callback")
                if self._auto_reconnect:
                    self._start_supervisor()

    async def _dispatch(self, payload: Dict[str, Any]) -> None:
        for callback in list(self._raw_callbacks):
            try:
                await _call(callback, payload)
            except Exception:  # noqa: BLE001 - one bad subscriber must not stop the reader
                _LOGGER.exception("Error in FanSync message callback")

        request_id = payload.get("id")
        if request_id in self._waiting and "response" in payload:
            # Remove it now, so a second reply with the same id (the device's
            # acknowledgement of a set) is not matched to it again.
            future = self._waiting.pop(request_id)
            if not future.done():
                future.set_result(payload)
            return
        # Captured traffic shows two replies carrying a set's id. The cloud's
        # came first (handled above); this later one is the device's own.
        if payload.get("response") == "set" and request_id in self._unacked:
            device, values = self._unacked.pop(request_id)
            ack = DeviceAck(
                device=device,
                request_id=request_id,
                values=values,
                ok=payload.get("status") == "ok",
            )
            waiter = self._device_acks.get(request_id)
            if waiter is not None and not waiter.done():
                waiter.set_result(ack)
            for callback in list(self._ack_callbacks):
                try:
                    await _call(callback, ack)
                except Exception:  # noqa: BLE001 - one bad subscriber must not stop the reader
                    _LOGGER.exception("Error in FanSync acknowledgement callback")
            # Some acknowledgements carry the device's new status; treat that
            # as a report from the device.
            status = (payload.get("data") or {}).get("status")
            if isinstance(status, dict):
                event = _as_device_change(
                    {"event": "device_change", "data": {"device": device, "status": status}}
                )
                if event is not None:
                    await self._emit(event)
            return

        event = _as_device_change(payload)
        if event is not None:
            await self._emit(event)
            return
        _LOGGER.debug("Ignoring message: %.200s", payload)

    async def _emit(self, event: DeviceChangeEvent) -> None:
        for callback in list(self._event_callbacks):
            try:
                await _call(callback, event)
            except Exception:  # noqa: BLE001 - one bad subscriber must not stop the reader
                _LOGGER.exception("Error in FanSync event callback")

    def _fail_waiting(self, error: Exception) -> None:
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(error)
        self._waiting.clear()
        for future in self._device_acks.values():
            if not future.done():
                future.set_result(None)
        self._device_acks.clear()

    async def _request(self, request: Request) -> Dict[str, Any]:
        """Send a request and return the response with the same id."""
        if self._ws is None or self._ws.closed:
            raise NotConnected("Not connected to FanSync")
        future = asyncio.get_running_loop().create_future()
        self._waiting[request.id] = future
        try:
            await self._ws.send_str(request.model_dump_json())
            response = await asyncio.wait_for(future, self._timeout)
        except asyncio.TimeoutError as err:
            raise TimedOutException(f"No response to {request.request}") from err
        except (aiohttp.ClientError, OSError) as err:
            raise FanSyncConnectionError(f"{request.request} failed: {err}") from err
        finally:
            self._waiting.pop(request.id, None)
        if response.get("status") != "ok":
            raise RequestFailed(request.request, response)
        return response

    # Requests

    async def list_devices(self) -> ListDevicesResponse:
        """Return the devices on the account."""
        request = ListDevicesRequest(id=next(self._ids))
        return _parse(ListDevicesResponse, request, await self._request(request))

    async def get_device(self, device_id: str) -> GetDeviceResponse:
        """Return a device's full state."""
        request = GetDeviceRequest(id=next(self._ids), device=device_id)
        return _parse(GetDeviceResponse, request, await self._request(request))

    async def set_device(
        self,
        device_id: str,
        values: Dict[str, int],
        *,
        wait_for_device: bool = False,
    ) -> bool:
        """Change status values on a device, e.g. {"H00": 1, "H02": 40}.

        The cloud acknowledges the request before the device acts on it. The
        device then sends its own acknowledgement, and its real new state
        arrives as a device_change event. Some fans acknowledge a power change
        without sending an event, so the acknowledgement can be the only sign
        that the device got it.

        With wait_for_device, also wait (up to the timeout) for the device's
        acknowledgement and return whether it arrived with status "ok".
        Otherwise return True once the cloud has accepted the request.
        """
        request = SetRequest(id=next(self._ids), device=device_id, data=values)
        self._unacked[request.id] = (device_id, dict(request.data))
        while len(self._unacked) > _MAX_UNACKED_SETS:
            self._unacked.popitem(last=False)
        if not wait_for_device:
            await self._request(request)
            return True

        waiter = asyncio.get_running_loop().create_future()
        self._device_acks[request.id] = waiter
        try:
            await self._request(request)
            ack = await asyncio.wait_for(waiter, self._timeout)
        except asyncio.TimeoutError:
            _LOGGER.debug("Device %s did not acknowledge %s", device_id, values)
            return False
        finally:
            self._device_acks.pop(request.id, None)
        return ack is not None and ack.ok

    async def provision_token(self, expires_in: int = 2592000) -> ProvisionTokenResponse:
        """Ask for a longer-lived token, as the phone app does after login."""
        request = ProvisionTokenRequest(
            id=next(self._ids),
            data=ProvisionTokenRequest.Data(expires_in=expires_in),
        )
        return _parse(ProvisionTokenResponse, request, await self._request(request))

    async def fetch_info_model(self) -> Dict[str, Any]:
        """Return the device-family descriptions; no login needed."""
        try:
            async with self._get_session().get(
                self._base_url + INFO_MODEL_PATH,
                timeout=aiohttp.ClientTimeout(total=self._timeout * 3),
                **self._ssl,
            ) as response:
                response.raise_for_status()
                return await response.json(content_type=None)
        except asyncio.TimeoutError as err:
            raise TimedOutException("info-model timed out") from err
        except aiohttp.ClientError as err:
            raise _connection_error(err, "info-model failed") from err
        except ValueError as err:
            raise FanSyncConnectionError(f"info-model failed: {err}") from err

    # Subscriptions

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        """Call callback (sync or async) with every device_change event.

        Returns a function that unsubscribes.
        """
        self._event_callbacks.append(callback)
        return lambda: _remove(self._event_callbacks, callback)

    def subscribe_acks(self, callback: AckCallback) -> Callable[[], None]:
        """Call callback (sync or async) with each device acknowledgement.

        A device acknowledges a set once it has received it. Some fans apply a
        change and acknowledge it without sending a device_change event, so
        this can be the only confirmation. Returns a function that unsubscribes.
        """
        self._ack_callbacks.append(callback)
        return lambda: _remove(self._ack_callbacks, callback)

    def subscribe_raw(self, callback: RawCallback) -> Callable[[], None]:
        """Call callback (sync or async) with every message the cloud sends.

        For diagnostics and for message types this library does not model.
        Returns a function that unsubscribes.
        """
        self._raw_callbacks.append(callback)
        return lambda: _remove(self._raw_callbacks, callback)

    def on_reconnect(self, callback: DisconnectCallback) -> Callable[[], None]:
        """Call callback (sync or async) after auto_reconnect logs in again.

        Changes made while disconnected were not pushed, so this is the time
        to read the devices again. Returns a function that unsubscribes.
        """
        self._reconnect_callbacks.append(callback)
        return lambda: _remove(self._reconnect_callbacks, callback)

    def on_reconnect_error(self, callback: ReconnectErrorCallback) -> Callable[[], None]:
        """Call callback(error) after each failed auto_reconnect attempt.

        An AuthFailed that is not a WebsocketAuthException means retrying
        has stopped. Returns a function that unsubscribes.
        """
        self._reconnect_error_callbacks.append(callback)
        return lambda: _remove(self._reconnect_error_callbacks, callback)

    def on_disconnect(self, callback: DisconnectCallback) -> Callable[[], None]:
        """Call callback when the websocket closes unexpectedly.

        Returns a function that unsubscribes.
        """
        self._disconnect_callbacks.append(callback)
        return lambda: _remove(self._disconnect_callbacks, callback)


def _as_device_change(payload: Dict[str, Any]) -> Optional[DeviceChangeEvent]:
    """Return a push as a DeviceChangeEvent, or None if it is not one.

    The observed shape is {"event": "device_change", "data": {"device": ...,
    "changes": {"status": {...}}}}. A status placed directly under data is
    accepted as well, in case the cloud ever sends it that way.
    """
    if "response" in payload:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    device = data.get("device") or payload.get("device")
    status = (data.get("changes") or {}).get("status")
    if status is None:
        status = data.get("status")
    if payload.get("event") not in (None, "device_change"):
        return None
    if not isinstance(device, str) or not isinstance(status, dict):
        return None
    try:
        return DeviceChangeEvent(
            event="device_change",
            data=DeviceChangeEvent.Data(
                device=device, changes=DeviceChangeEvent.Data.Changes(status=status)
            ),
        )
    except ValueError:
        _LOGGER.debug("Ignoring malformed push: %.200s", payload)
        return None


_Model = TypeVar("_Model", bound=BaseModel)


def _parse(model: Type[_Model], request: Request, payload: Dict[str, Any]) -> _Model:
    """Return the payload as model, or raise InvalidResponse."""
    try:
        return model(**payload)
    except ValidationError as err:
        raise InvalidResponse(request.request, payload) from err


def _connection_error(err: aiohttp.ClientError, what: str) -> FanSyncConnectionError:
    """Return the library exception for an aiohttp failure."""
    if isinstance(err, aiohttp.ClientConnectorCertificateError):
        return CertificateError(
            f"{what}: the FanSync cloud's certificate was rejected ({err}). "
            "Pass verify_ssl=False to connect without checking it."
        )
    return FanSyncConnectionError(f"{what}: {err}")


async def _call(callback: Callable, *args: Any) -> None:
    result = callback(*args)
    if asyncio.iscoroutine(result):
        await result


def _remove(callbacks: list, callback: Callable) -> None:
    if callback in callbacks:
        callbacks.remove(callback)
