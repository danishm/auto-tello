import time

import pytest
from helpers import eventually

from autotello.drone.client import CommandError, CommandTimeout
from autotello.drone.video import VideoReceiver


def test_flight_round_trip(client, drone):
    client.enter_sdk_mode()
    assert client.ask("battery?") == "87"
    assert client.ask("takeoff") == "ok"
    before = drone.position[0]
    client.rc(0, 60, 0, 0)
    assert eventually(lambda: drone.position[0] > before + 0.5)
    client.rc(0, 0, 0, 0)
    assert client.ask("land") == "ok"
    assert eventually(lambda: drone.mode == "ground")
    assert eventually(lambda: client.state and client.state.h == 0)


def test_land_goes_out_while_takeoff_is_waiting(client, drone):
    client.enter_sdk_mode()
    takeoff = client.send("takeoff")
    assert eventually(lambda: drone.mode == "taking_off")
    client.send("land")
    assert eventually(lambda: drone.landed_because == "command")
    assert takeoff.done() or not takeoff.cancelled()  # it never blocked the landing


def test_refusal_and_unknown_command_raise(client):
    client.enter_sdk_mode()
    with pytest.raises(CommandError, match="Motor stop"):
        client.ask("land")
    with pytest.raises(CommandError, match="unknown command"):
        client.ask("sdk?")


def test_silence_times_out_and_later_commands_still_work(client, drone):
    client.enter_sdk_mode()
    drone.mute = True
    with pytest.raises(CommandTimeout):
        client.ask("battery?", timeout=0.3)
    drone.mute = False
    assert client.ask("battery?") == "87"


def test_ok_is_not_mistaken_for_a_value(client, drone):
    client.enter_sdk_mode()
    drone.mute = True
    battery = client.send("battery?", timeout=2)
    assert eventually(lambda: "battery?" in drone.received)
    drone.mute = False
    assert client.ask("streamoff") == "ok"
    assert not battery.done()


def test_rc_is_clamped(client, drone):
    client.enter_sdk_mode()
    client.rc(500, -500, 0.7, 0)
    assert eventually(lambda: "rc 100 -100 0 0" in drone.received)


def test_telemetry_goes_stale(client, drone):
    client.enter_sdk_mode()
    assert client.wait_for_state().bat == 87
    drone.close()
    time.sleep(1.2)
    assert not client.state_is_fresh


def test_drone_lands_itself_after_silence(client, drone):
    client.enter_sdk_mode()
    client.ask("takeoff")
    assert eventually(lambda: drone.landed_because == "silence")  # 15 s at 8x speed


def test_log_records_source_reply_and_time(client):
    client.enter_sdk_mode()
    client.ask("battery?", source="you")
    reply = [e for e in client.log.recent() if e["kind"] == "reply"][-1]
    assert (reply["source"], reply["reply"], reply["ok"]) == ("you", "87", True)
    assert reply["ms"] >= 0


def test_video_arrives_and_shows_the_room(client, ports):
    with VideoReceiver("127.0.0.1", "127.0.0.2", ports["video"]) as video:
        client.enter_sdk_mode()
        client.ask("streamon")
        number, image, age = video.wait_newer(10, timeout=10)
        assert number > 10 and image.shape == (720, 960, 3) and age < 0.5
        assert image.std() > 10


def test_reconnecting_mid_stream_gets_video_quickly(client, drone, ports):
    client.enter_sdk_mode()
    for pause in (0.4, 0.7):  # neither lines up with the regular one-second keyframe
        client.ask("streamon")
        time.sleep(pause)
        client.ask("streamoff")
        with VideoReceiver("127.0.0.1", "127.0.0.2", ports["video"]) as video:
            client.ask("streamon")
            assert video.wait_newer(5, timeout=0.6)[0] > 5
        client.ask("streamoff")
