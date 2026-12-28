"""Public interface for the FanSync client library."""

from open_fansync.client import DeviceAck, FanSyncClient, ReconnectPolicy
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
    Credentials,
    DeviceChangeEvent,
    GetDeviceResponse,
    ListDevicesResponse,
    LoginResponse,
    Response,
)

__all__ = [
    "AuthFailed",
    "Credentials",
    "DeviceAck",
    "DeviceChangeEvent",
    "FanSyncClient",
    "CertificateError",
    "FanSyncConnectionError",
    "FanSyncError",
    "InvalidResponse",
    "NotConnected",
    "ReconnectPolicy",
    "GetDeviceResponse",
    "ListDevicesResponse",
    "LoginResponse",
    "RequestFailed",
    "Response",
    "TimedOutException",
    "WebsocketAlreadyConnectedException",
    "WebsocketAuthException",
]
