"""Shared helpers for the open_fansync tests."""

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent


def load(name: str) -> dict:
    """Load a captured message, e.g. load("websocket/get_response.json")."""
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def captured():
    return load
