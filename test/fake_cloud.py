"""A local stand-in for the FanSync cloud, built from captured traffic.

It reproduces the behaviour the client has to cope with:
- a set gets two replies carrying its id, the cloud's and then the
  device's, followed by a device_change push;
- string values in a set are acknowledged but ignored, as the real cloud does;
- events can arrive before the response to an unrelated request.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

from aiohttp import WSMsgType, web

from .conftest import load

EMAIL = "user@example.com"
PASSWORD = "hunter2"
TOKEN = "fake-token"
DEVICE = "AABBCCDDEEFF000000000000"


class FakeCloud:
    def __init__(self) -> None:
        self.status: Dict[str, int] = dict(load("websocket/get_response.json")["data"]["status"])
        self.received: List[Dict[str, Any]] = []
        self.http_logins = 0
        self.accept_ws_login = True
        self.silent_requests: set = set()  # request types to never answer
        # Request type -> how many more of them to leave unanswered.
        self.skip_requests: Dict[str, int] = {}
        self.event_before_get = False
        self.device_acks = True
        # Sent as soon as a websocket opens, before the client logs in.
        self.greeting: Optional[Dict[str, Any]] = None
        # The device's acknowledgement of a set also carries its new status.
        self.ack_with_status = False
        # Replaces the data of a get reply, e.g. {} for an offline device.
        self.get_data: Optional[Dict[str, Any]] = None
        # Raw frames to send before answering the next request.
        self.junk_before_reply: List[Any] = []
        self.http_status: Optional[int] = None  # force an HTTP login status
        self.http_delay = 0.0
        self.http_body: Optional[str] = None  # a 200 login reply with this body
        self.phone_status: Optional[int] = None  # refuse the websocket upgrade
        self.autoping = True  # False: never answer the client's pings
        self.get_delay = 0.0  # answer gets this many seconds late
        self.sockets: List[web.WebSocketResponse] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/api:1/session", self._session)
        app.router.add_get("/api:1/info-model", self._info_model)
        app.router.add_get("/api:1/phone", self._phone)
        return app

    async def _session(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.http_logins += 1
        if self.http_delay:
            await asyncio.sleep(self.http_delay)
        if self.http_status is not None:
            return web.json_response({"error": "forced"}, status=self.http_status)
        if self.http_body is not None:
            return web.Response(text=self.http_body, content_type="text/html")
        if body != {"email": EMAIL, "password": PASSWORD}:
            return web.json_response({"error": "bad login"}, status=401)
        return web.json_response({"id": "12345", "token": TOKEN})

    async def _info_model(self, request: web.Request) -> web.Response:
        return web.json_response(load("http/info-model.json"))

    def _event(self) -> Dict[str, Any]:
        return {
            "data": {"changes": {"status": dict(self.status)}, "device": DEVICE},
            "event": "device_change",
        }

    async def push(self) -> None:
        """Send a device_change event to every connected client."""
        for ws in self.sockets:
            await ws.send_json(self._event())

    async def drop_connections(self) -> None:
        for ws in list(self.sockets):
            await ws.close()

    async def _phone(self, request: web.Request) -> web.WebSocketResponse:
        if self.phone_status is not None:
            return web.Response(status=self.phone_status)
        ws = web.WebSocketResponse(autoping=self.autoping)
        await ws.prepare(request)
        self.sockets.append(ws)
        if self.greeting is not None:
            await ws.send_json(self.greeting)
        try:
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    continue
                payload = json.loads(message.data)
                self.received.append(payload)
                await self._handle(ws, payload)
        finally:
            self.sockets.remove(ws)
        return ws

    async def _handle(self, ws: web.WebSocketResponse, payload: Dict[str, Any]) -> None:
        kind, request_id = payload["request"], payload["id"]
        if kind in self.silent_requests:
            return
        if self.skip_requests.get(kind):
            self.skip_requests[kind] -= 1
            return

        def reply(**extra: Any) -> Dict[str, Any]:
            return {"status": "ok", "response": kind, "id": request_id, **extra}

        for frame in self.junk_before_reply:
            if isinstance(frame, bytes):
                await ws.send_bytes(frame)
            else:
                await ws.send_str(frame if isinstance(frame, str) else json.dumps(frame))
        self.junk_before_reply = []

        if kind == "login":
            ok = payload["data"]["token"] == TOKEN and self.accept_ws_login
            await ws.send_json(reply() if ok else {**reply(), "status": "error"})
        elif kind == "lst_device":
            await ws.send_json(reply(data=load("websocket/lst_device_response.json")["data"]))
        elif kind == "get":
            if self.event_before_get:
                await ws.send_json(self._event())
            if self.get_delay:
                await asyncio.sleep(self.get_delay)
            data = load("websocket/get_response.json")["data"]
            data["status"] = dict(self.status)
            if self.get_data is not None:
                data = self.get_data
            await ws.send_json(reply(data=data))
        elif kind == "set":
            await ws.send_json(reply())
            values = payload["data"]
            if all(type(v) is int for v in values.values()):
                self.status.update(values)
                if self.device_acks:
                    await asyncio.sleep(0.01)
                    if self.ack_with_status:
                        await ws.send_json(reply(data={"status": dict(self.status)}))
                        return
                    await ws.send_json(reply())
                await ws.send_json(self._event())
        elif kind == "provision_token":
            await ws.send_json(
                reply(data={"token": "longer-token", "expires_in": payload["data"]["expires_in"]})
            )
        else:
            await ws.send_json({**reply(), "status": "error"})

    @staticmethod
    def find(received: List[Dict[str, Any]], kind: str) -> Optional[Dict[str, Any]]:
        return next((m for m in received if m["request"] == kind), None)
