"""Tank availability: the tank is online only while the Mixergy API gives fresh measurements.

Run: pip install pytest && pytest tests
"""

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

MIXERGY = Path(__file__).resolve().parents[1] / "custom_components" / "mixergy"

MEASUREMENT_URL = "https://mixergy.test/measurement"
SETTINGS_URL = "https://mixergy.test/settings"
SCHEDULE_URL = "https://mixergy.test/schedule"
LOGIN_URL = "https://mixergy.test/login"
ROOT_URL = "https://www.mixergy.io/api/v2"
ACCOUNT_URL = "https://mixergy.test/account"


class FakeClientError(Exception):
    pass


class FakeResponse:
    def __init__(self, status, body=None):
        self.status = status
        self._body = body or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, **_):
        return self._body

    async def text(self):
        return json.dumps(self._body)


class FakeSession:
    """Answers the Mixergy endpoints; `measurement` is a status code or an exception."""

    def __init__(self):
        self.measurement = 200
        self.logins = 0

    def get(self, url, headers=None):
        if url == MEASUREMENT_URL:
            if isinstance(self.measurement, Exception):
                raise self.measurement
            body = {
                "topTemperature": 47.5,
                "bottomTemperature": 30.1,
                "charge": 88.0,
                "state": json.dumps({"current": {"target": 0, "heat_source": "heatpump", "immersion": "Off"}}),
            }
            return FakeResponse(self.measurement, body)
        if url == ROOT_URL:
            return FakeResponse(200, {"_links": {"account": {"href": ACCOUNT_URL}}})
        if url == ACCOUNT_URL:
            return FakeResponse(200, {"_links": {"login": {"href": LOGIN_URL}}})
        return FakeResponse(404)

    def post(self, url, json=None):
        self.logins += 1
        return FakeResponse(201, {"token": f"token-{self.logins}"})


@pytest.fixture
def session(monkeypatch):
    fake = FakeSession()
    ha = types.ModuleType("homeassistant")
    helpers = types.ModuleType("homeassistant.helpers")
    client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    client.async_get_clientsession = lambda hass, verify_ssl=True: fake
    helpers.aiohttp_client = client
    ha.helpers = helpers
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientError = FakeClientError
    for name, module in {"homeassistant": ha, "homeassistant.helpers": helpers,
                         "homeassistant.helpers.aiohttp_client": client, "aiohttp": aiohttp}.items():
        monkeypatch.setitem(sys.modules, name, module)
    return fake


@pytest.fixture
def tank(session, monkeypatch):
    package = types.ModuleType("mixergy_under_test")
    package.__path__ = [str(MIXERGY)]
    monkeypatch.setitem(sys.modules, "mixergy_under_test", package)
    for name in ("const", "tank"):
        spec = importlib.util.spec_from_file_location(f"mixergy_under_test.{name}", MIXERGY / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    asyncio.set_event_loop(asyncio.new_event_loop())  # Tank() asks for the current loop
    hass = types.SimpleNamespace(bus=types.SimpleNamespace(async_fire=lambda *a, **k: None))
    t = module.Tank(hass, "user", "password", "mx000000")
    # Skip discovery of the tank's URLs; it's done once and isn't what's under test.
    t._login_url = LOGIN_URL
    t._latest_measurement_url = MEASUREMENT_URL
    t._settings_url = SETTINGS_URL
    t._schedule_url = SCHEDULE_URL
    t._token = "token-0"
    return t


def _fetch(tank):
    asyncio.get_event_loop().run_until_complete(tank.fetch_data())


def test_tank_is_unavailable_until_its_first_reading(tank):
    assert tank.online is False


def test_a_fresh_reading_makes_the_tank_available(tank):
    _fetch(tank)
    assert tank.online is True
    assert tank.charge == 88.0
    assert tank.hot_water_temperature == 47.5


def test_a_failed_reading_makes_the_tank_unavailable(tank, session):
    _fetch(tank)
    session.measurement = 503
    _fetch(tank)
    assert tank.online is False


@pytest.mark.parametrize("error", [FakeClientError("Network unreachable"), asyncio.TimeoutError()])
def test_a_connection_error_or_timeout_makes_the_tank_unavailable(tank, session, error):
    _fetch(tank)
    session.measurement = error
    _fetch(tank)
    assert tank.online is False


def test_entities_are_told_when_the_tank_goes_unavailable(tank, session):
    updates = []
    tank.register_callback(lambda: updates.append(tank.online))
    session.measurement = FakeClientError("Network unreachable")
    _fetch(tank)
    assert updates == [False]


def test_a_rejected_token_is_dropped_so_the_next_poll_logs_in_again(tank, session):
    session.measurement = 401
    _fetch(tank)
    assert tank.online is False
    session.measurement = 200
    _fetch(tank)
    assert session.logins == 1
    assert tank.online is True


def test_the_tank_recovers_when_readings_return(tank, session):
    session.measurement = 503
    _fetch(tank)
    session.measurement = 200
    _fetch(tank)
    assert tank.online is True


def test_entities_take_their_availability_from_the_tank():
    assert "return self._tank.online" in (MIXERGY / "mixergy_entity.py").read_text()
