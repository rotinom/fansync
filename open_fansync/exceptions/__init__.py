"""Errors raised by open_fansync. Catch FanSyncError to handle all of them."""


class FanSyncError(Exception):
    """Base class for every open_fansync error."""


class AuthFailed(FanSyncError):
    """The FanSync cloud rejected the email, password or token."""


class WebsocketAuthException(AuthFailed):
    """The websocket login was rejected."""


class FanSyncConnectionError(FanSyncError):
    """The FanSync cloud could not be reached, or the connection dropped."""


class NotConnected(FanSyncConnectionError):
    """A request was made while the client is not connected.

    With auto_reconnect, the client is already trying to reconnect.
    """


class CertificateError(FanSyncConnectionError):
    """The FanSync cloud's TLS certificate failed verification.

    Pass verify_ssl=False to FanSyncClient to connect anyway.
    """


class TimedOutException(FanSyncConnectionError):
    """The FanSync cloud did not answer in time."""


class WebsocketAlreadyConnectedException(FanSyncError):
    """login() was called on a client that is already connected."""


class RequestFailed(FanSyncError):
    """The FanSync cloud answered a request with a status other than "ok"."""

    def __init__(self, request: str, response: dict):
        super().__init__(f"{request} failed: {response}")
        self.request = request
        self.response = response


class InvalidResponse(RequestFailed):
    """The FanSync cloud answered, but not in a shape the client understands.

    A device that is offline can make the cloud answer a get without the
    usual fields.
    """
