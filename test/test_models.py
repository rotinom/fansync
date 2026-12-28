"""Models must produce exactly what the phone app sends and accept what the cloud returns."""

import json

import pytest
from pydantic import SecretStr, ValidationError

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
    Response,
    SetRequest,
    WsLoginResponse,
)

from .conftest import load

DEVICE = "AABBCCDDEEFF000000000000"


def wire(model) -> dict:
    """What actually goes over the websocket."""
    return json.loads(model.model_dump_json())


# Requests: compare against captures of the phone app


def test_set_request_matches_app():
    request = SetRequest(id=8, device=DEVICE, data={"H00": 1})
    assert wire(request) == load("websocket/set_request.json")


def test_set_request_sends_integers_not_strings():
    """The cloud acknowledges string values but the device ignores them."""
    payload = SetRequest(id=1, device=DEVICE, data={"H00": 1, "H02": 40}).model_dump_json()
    assert '"H00":1' in payload and '"H02":40' in payload
    assert '"1"' not in payload and '"40"' not in payload


def test_set_request_converts_numeric_strings():
    request = SetRequest(id=1, device=DEVICE, data={"H02": "40", "H0B": "0"})
    assert request.data == {"H02": 40, "H0B": 0}
    assert all(type(v) is int for v in request.data.values())


@pytest.mark.parametrize("bad", ["on", "4.5", "", None, [1]])
def test_set_request_rejects_non_numbers(bad):
    with pytest.raises(ValidationError):
        SetRequest(id=1, device=DEVICE, data={"H00": bad})


def test_login_request_matches_app():
    request = LoginRequest(id=1, data=LoginRequest.Data(token=SecretStr("some_token")))
    assert wire(request) == load("websocket/login_request.json")


def test_login_request_hides_token_in_repr():
    request = LoginRequest(id=1, data=LoginRequest.Data(token=SecretStr("some_token")))
    assert "some_token" not in repr(request)


def test_list_devices_request_matches_app():
    """The request name is built in; callers do not have to know it."""
    assert wire(ListDevicesRequest(id=2)) == load("websocket/lst_device_request.json")


def test_get_device_request_matches_capture():
    request = GetDeviceRequest(id=3, device=load("websocket/get_request.json")["device"])
    assert wire(request) == load("websocket/get_request.json")


def test_provision_token_request_matches_app():
    request = ProvisionTokenRequest(id=2, data=ProvisionTokenRequest.Data())
    assert wire(request) == load("websocket/provision_token_request.json")


# Responses and events: parse captures of the cloud


def test_login_response():
    response = WsLoginResponse(**load("websocket/login_response.json"))
    assert (response.id, response.status, response.response) == (1, "ok", "login")


def test_set_response():
    response = Response(**load("websocket/set_response.json"))
    assert (response.id, response.status) == (8, "ok")


def test_list_devices_response():
    response = ListDevicesResponse(**load("websocket/lst_device_response.json"))
    (device,) = response.data
    assert device.device == DEVICE
    assert device.properties.displayName == "Fan"


def test_list_devices_response_tolerates_missing_owner():
    raw = load("websocket/lst_device_response.json")
    del raw["data"][0]["owner"]
    assert ListDevicesResponse(**raw).data[0].owner is None


def test_get_device_response_status_values_are_integers():
    response = GetDeviceResponse(**load("websocket/get_response.json"))
    assert response.data.status["H02"] == 86
    assert all(type(v) is int for v in response.data.status.values())
    assert response.data.profile.esh.model == "OdynCustom-FDR1L2"


def test_device_change_event():
    event = DeviceChangeEvent(**load("websocket/device_change_event.json"))
    assert event.event == "device_change"
    assert event.data.device == DEVICE
    assert event.data.changes.status["H00"] == 1


def test_provision_token_response():
    response = ProvisionTokenResponse(**load("websocket/provision_token_response.json"))
    assert response.data.expires_in == 1691521373


def test_http_ids_arrive_as_strings_and_become_integers():
    """The HTTP API quotes numeric ids; the models convert them."""
    assert LoginResponse(**load("http/login_response.json")).id == 12345
    assert Response(**load("http/session_response.json")).id == 12345


def test_device_list_tolerates_missing_fields_and_keeps_hints():
    """Accounts differ: missing optional fields must not break listing."""
    listed = ListDevicesResponse(
        id=2,
        status="ok",
        data=[
            {"device": "A", "properties": {"displayName": "Porch"}},
            {
                "device": "B",
                "properties": {
                    "displayName": "Den",
                    "hideLightDimmer": True,
                    "hideFanDirection": False,
                    "somethingNew": 1,
                },
            },
        ],
    )
    first, second = (d.properties for d in listed.data)
    assert first.hideLightDimmer is None and first.deviceHasBeenConfigured is None
    assert second.hideLightDimmer is True and second.hideFanDirection is False
    assert second.model_extra == {"somethingNew": 1}


def test_device_tolerates_missing_profile_details():
    got = GetDeviceResponse(
        id=3,
        status="ok",
        data={
            "status": {"H00": 1},
            "profile": {"module": {}, "esh": {"model": "Kute60-FD6R1L5"}},
            "device": "A",
        },
    )
    assert got.data.profile.esh.model == "Kute60-FD6R1L5"
    assert got.data.fields == [] and got.data.connected is None
