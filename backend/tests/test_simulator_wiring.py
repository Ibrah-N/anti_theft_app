"""Step 1.9: simulator.py is wired to a certificate and nothing else.

The simulator needs heavy camera and video libraries (cv2, aiortc, av ...) that the backend does not
install, so they are replaced here by empty stand-ins. What is tested is the simulator's OWN start-up:
who it says it is, how it connects, and what it refuses.
"""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests import device_certs
from tests.test_board_credentials import write_board

BACKEND = Path(__file__).resolve().parents[1]


class _Module(types.ModuleType):
    """A stand-in library: any name you ask for is a harmless fake."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


@pytest.fixture
def load_simulator(monkeypatch, tmp_path):
    for name in (
        "cv2",
        "numpy",
        "av",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "aiortc",
        "aiortc.mediastreams",
        "aiortc.sdp",
    ):
        fake = _Module(name)
        monkeypatch.setitem(sys.modules, name, fake)
    sys.modules["aiortc"].VideoStreamTrack = type("VideoStreamTrack", (), {})
    sys.modules["aiortc.mediastreams"].MediaStreamError = type("MediaStreamError", (Exception,), {})
    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda *a, **k: False  # never read a real .env during tests
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    monkeypatch.syspath_prepend(str(BACKEND))
    for name in (
        "MQTT_HOST",
        "MQTT_PORT",
        "BACKEND_URL",
        "VIGILX_BOARD_DIR",
        "VIGILX_SERVER_CA",
        "SD_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SD_DIR", str(tmp_path / "sd"))
    monkeypatch.delitem(sys.modules, "event_recorder", raising=False)
    monkeypatch.delitem(sys.modules, "board_credentials", raising=False)

    def load(*argv):
        monkeypatch.setattr(sys, "argv", ["simulator.py", *argv])
        spec = importlib.util.spec_from_file_location(
            "simulator_under_test", BACKEND / "simulator.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return load


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "trust").mkdir()
    return write_board(
        tmp_path / "board", device_certs.Authority(tmp_path / "trust"), serial="STG-000501"
    )


def test_the_simulator_is_the_board_named_in_its_certificate(load_simulator, folder):
    sim = load_simulator("--board", str(folder))
    assert sim.DEVICE_ID == "STG-000501"
    assert sim.TOPIC_SENSORS == "sg/STG-000501/sensors"
    assert sim.MQTT_HOST == "vigilx-staging.duckdns.org" and sim.MQTT_PORT == 8894
    assert sim.BACKEND_URL == "https://vigilx-staging.duckdns.org:8444"


def test_it_connects_with_the_certificate_and_no_password(load_simulator, folder):
    sim = load_simulator("--board", str(folder))
    assert sim.client._username is None and sim.client._password is None
    assert sim.client._ssl_context is not None  # TLS with the client certificate loaded
    assert sim.recorder.ssl_context is not None
    assert not hasattr(sim, "MQTT_PASSWORD") and not hasattr(sim, "DEVICE_KEY")


def test_the_board_folder_can_come_from_the_environment(load_simulator, folder, monkeypatch):
    monkeypatch.setenv("VIGILX_BOARD_DIR", str(folder))
    assert load_simulator().DEVICE_ID == "STG-000501"


def test_it_will_not_start_without_a_board(load_simulator):
    with pytest.raises(SystemExit, match="no board folder"):
        load_simulator()


def test_it_will_not_start_with_a_broken_folder(load_simulator, tmp_path):
    (tmp_path / "bad").mkdir()
    with pytest.raises(SystemExit, match="Cannot start"):
        load_simulator("--board", str(tmp_path / "bad"))


@pytest.mark.parametrize(
    "variable,value",
    [
        ("MQTT_HOST", "vigilx.duckdns.org"),  # production broker
        ("BACKEND_URL", "https://vigilx.duckdns.org"),  # production API
        ("BACKEND_URL", "https://evil.example.com:8444/x"),
    ],
)
def test_it_refuses_to_talk_to_production_or_strangers(
    load_simulator, folder, monkeypatch, variable, value
):
    monkeypatch.setenv(variable, value)
    with pytest.raises(SystemExit, match="not our staging server"):
        load_simulator("--board", str(folder))


def test_no_password_or_key_setting_is_left_in_the_simulator_files():
    text = (BACKEND / "simulator.py").read_text() + (BACKEND / "event_recorder.py").read_text()
    for forbidden in (
        "MQTT_PASSWORD",
        "MQTT_USERNAME",
        "username_pw_set",
        "X-Device-Key",
        "DEVICE_KEY",
        "esp-001",
    ):
        assert forbidden not in text, forbidden


def test_clips_are_sent_with_the_certificate_and_no_old_key_headers(
    load_simulator, folder, monkeypatch
):
    sim = load_simulator("--board", str(folder))
    seen = {}

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout=None, context=None):
        seen["context"], seen["headers"] = context, dict(request.header_items())
        return Reply()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert sim.recorder._http("POST", "/api/device/clips", b"{}") == (200, {})
    assert seen["context"] is sim.recorder.ssl_context and seen["context"] is not None
    assert not any(name.lower().startswith("x-device") for name in seen["headers"])
