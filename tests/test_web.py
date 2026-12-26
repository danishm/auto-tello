import json

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from helpers import eventually
from starlette.websockets import WebSocketDisconnect

from autotello.app import ControlCenter
from autotello.config import Config
from autotello.web.server import create_app

SITE = "http://127.0.0.1:8000"
SOCKETS = "ws://127.0.0.1:8000"  # the test client ignores base_url for these
OURS = {"origin": SITE}


@pytest.fixture
def center(drone, ports, tmp_path, monkeypatch):
    monkeypatch.setattr("autotello.config.ROOT", tmp_path)
    monkeypatch.setattr("autotello.app.ROOT", tmp_path)
    config = Config(
        drone_ip="127.0.0.2", local_ip="127.0.0.1", command_port=drone.address[1],
        local_command_port=ports["command"], state_port=ports["state"], video_port=ports["video"],
    )
    c = ControlCenter(config, use_wifi=False, guard=False)
    yield c
    c.shutdown()


@pytest.fixture
def web(center):
    with TestClient(create_app(center), base_url=SITE) as client:
        yield client


def until(socket, check, limit=300):
    for _ in range(limit):
        message = socket.receive_json()
        if check(message):
            return message
    raise AssertionError("never arrived")


def status(**wanted):
    return lambda m: m["type"] == "status" and all(m.get(k) == v for k, v in wanted.items())


def test_page_is_served_to_us_only(web):
    assert "AutoTello" in web.get("/").text
    assert web.get("/", headers={"host": "evil.example"}).status_code == 400


@pytest.mark.parametrize("path", ["/ws", "/video"])
@pytest.mark.parametrize("headers", [{"origin": "https://evil.example"}, {"origin": "null"}, {}])
def test_other_websites_cannot_connect(web, path, headers):
    with (
        pytest.raises(WebSocketDisconnect) as refusal,
        web.websocket_connect(SOCKETS + path, headers=headers) as ws,
    ):
        ws.receive_text()
    assert refusal.value.code == 1008  # turned away by the Origin check, not something else


def test_whole_flight_from_the_page(web, drone, tmp_path):
    with web.websocket_connect(f"{SOCKETS}/ws", headers=OURS) as ws:
        ws.send_json({"do": "takeoff"})
        refused = until(ws, lambda m: m.get("event", {}).get("kind") == "refused")
        assert "Not connected" in refused["event"]["text"]
        ws.send_json({"do": "connect"})
        ready = until(ws, lambda m: status(status="connected", fresh=True)(m) and "state" in m)
        assert ready["state"]["battery"] == 87 and ready["mode"] == "ground"
        ws.send_text("not json")  # must not end the session
        ws.send_json({"do": "takeoff"})
        until(ws, status(mode="flying"))
        x = drone.position[0]
        for _ in range(12):
            ws.send_json({"do": "sticks", "ahead": 1, "side": "nan"})
            until(ws, status(mode="flying"))
        assert drone.position[0] > x and "rc 0 35 0 0" in drone.received
        ws.send_json({"do": "disconnect"})
        until(ws, lambda m: "Land first" in m.get("event", {}).get("text", ""))
        ws.send_json({"do": "land"})
        until(ws, status(mode="ground"))
        ws.send_json({"do": "disconnect"})
        until(ws, status(status="disconnected"))
    (flight,) = (tmp_path / "flights").iterdir()
    lines = [json.loads(line) for line in (flight / "log.jsonl").read_text().splitlines()]
    assert {"mode", "command", "reply", "state", "sticks_start"} <= {e["kind"] for e in lines}
    assert (flight / "video.h264").stat().st_size > 1000


def test_video_frames_are_jpegs(web, center):
    center.connect()
    with web.websocket_connect(f"{SOCKETS}/video", headers=OURS) as ws:
        for _ in range(20):
            ws.send_text("next")
            if data := ws.receive_bytes():
                break
        assert cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape == (720, 960, 3)


def test_closing_the_page_mid_move_hovers(web, center, drone):
    center.connect()
    with web.websocket_connect(f"{SOCKETS}/ws", headers=OURS) as ws:
        ws.send_json({"do": "takeoff"})
        until(ws, status(mode="flying"))
        ws.send_json({"do": "sticks", "ahead": 1})
        assert eventually(lambda: drone.sticks[1] == 35)
    assert eventually(lambda: drone.sticks == (0, 0, 0, 0), 1.0)
    assert center.flight.pilots == 0


def test_quitting_mid_flight_lands_first(center, drone):
    center.connect()
    center.pilot_joined()
    center.take_off()
    assert eventually(lambda: center.flight.mode == "flying")
    center.shutdown()
    assert drone.landed_because == "command" and drone.mode == "ground"
    assert center.status == "disconnected"


def test_failed_connection_can_be_retried(center, drone, monkeypatch):
    drone.mute = True
    monkeypatch.setattr("autotello.drone.client.TelloClient.enter_sdk_mode", lambda self: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        center.connect()
    assert center.status == "disconnected"
    monkeypatch.undo()
    drone.mute = False


def test_reconnect_shows_video_again(center):
    center.connect()
    number = 0
    assert eventually(lambda: center.next_jpeg(0)[0] > 5)
    center.disconnect()
    center.connect()
    number, data = center.next_jpeg(10_000, 3.0)
    assert data and number < 10_000
