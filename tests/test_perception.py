import numpy as np
import pytest
from helpers import eventually

from autotello.config import Config
from autotello.control.arbiter import Sticks
from autotello.control.loop import FlightController
from autotello.perception.distance import MAX_RANGE_M, SIZE, measure
from autotello.perception.eyes import Eyes, Reading
from autotello.perception.guard import Guard
from autotello.sim.fake_tello import ROOM, render_room

MODEL = Config().depth_model
AHEAD = Sticks(ahead=100)


def seen_from(distance: float, height: float = 0.9, scale=8.0, offset=-1.5, noise=0.05):
    """What a perfect depth model with unknown scale and offset would say, facing a wall."""
    _, depth = render_room((ROOM[0] - distance, 2.5, height), 0.0, SIZE)
    return scale / depth + offset + np.random.default_rng(1).normal(0, noise, depth.shape)


@pytest.mark.parametrize("distance", [1.8, 2.5, 3.5, 5.0])
@pytest.mark.parametrize("scale, offset", [(8.0, -1.5), (5.0, 0.5), (12.0, -2.8)])
def test_distances_are_right_whatever_the_models_scale(distance, scale, offset):
    result, _ = measure(seen_from(distance, scale=scale, offset=offset), 0.9, 0)
    assert result.ahead == pytest.approx(distance, rel=0.12)


@pytest.mark.parametrize("distance", [0.3, 0.5, 0.8, 1.0, 1.2])
def test_never_reports_much_more_room_than_there_is(distance):
    """This close the floor is leaving the picture; "can't tell" is fine, "far away" is not."""
    for seed in range(5):
        result, _ = measure(seen_from(distance), 0.9, 0, seed)
        assert result.ahead is None or result.ahead < distance + 0.3


def test_does_not_guess_from_noise_or_on_the_ground():
    noise = np.random.default_rng(0).uniform(0, 5, SIZE[::-1])
    assert measure(noise, 0.9, 0)[0].ahead is None
    assert measure(np.zeros(SIZE[::-1]), 0.9, 0)[0].ahead is None
    assert measure(seen_from(3.0), 0.1, 0)[0].ahead is None


@pytest.fixture
def guard():
    clock = [100.0]
    g = Guard(1.0, lambda: clock[0])
    g.now = clock
    return g


def look(guard, *distances):
    for d in distances:
        guard.now[0] += 0.15
        guard.see(Reading(d, guard.now[0], 0.5, None))


def test_guard_slows_then_stops(guard):
    look(guard, 6.0, 6.0, 6.0)
    assert guard.limit(AHEAD) == (AHEAD, "clear")
    look(guard, 2.0)
    assert guard.limit(AHEAD) == (Sticks(ahead=35), "slow")
    assert guard.limit(Sticks(ahead=20)) == (Sticks(ahead=20), "clear")
    look(guard, 0.9)
    assert guard.limit(AHEAD) == (Sticks(ahead=0), "stop")


def test_guard_leaves_other_directions_alone(guard):
    look(guard, 0.5)
    away = Sticks(side=50, ahead=-60, up=20, turn=30)
    assert guard.limit(away) == (away, "clear")
    assert guard.limit(Sticks(side=50, ahead=60, turn=30))[0] == Sticks(side=50, ahead=0, turn=30)


def test_guard_blocks_when_it_cannot_tell(guard):
    assert guard.limit(AHEAD) == (Sticks(), "blind")
    look(guard, 5.0, 5.0, None)
    assert guard.limit(AHEAD)[1] == "blind"
    look(guard, 5.0, 5.0)
    assert guard.limit(AHEAD)[1] == "clear"
    guard.now[0] += 1.0  # pictures stopped coming
    assert guard.limit(AHEAD)[1] == "blind"


def test_one_bad_far_reading_does_not_open_the_way(guard):
    look(guard, 0.8, 0.8, 5.0)
    assert guard.limit(AHEAD)[1] == "stop"
    look(guard, 5.0)
    assert guard.limit(AHEAD)[1] == "clear"


class FakeEyes:
    reading = None


@pytest.fixture
def guarded(client):
    client.enter_sdk_mode()
    assert client.wait_for_state()
    flight = FlightController(client, client.log, guard=Guard(1.0), eyes=FakeEyes())
    flight.pilots = 1
    flight.start()
    flight.take_off()
    assert eventually(lambda: flight.mode == "flying")
    yield flight
    flight.close()


def push(flight, check, distance, timeout=2.0):
    import time

    def step():
        flight.eyes.reading = Reading(distance, time.monotonic(), 0.5, None)
        flight.arbiter.human("test", Sticks(ahead=60))
        return check()

    return eventually(step, timeout)


def test_guard_acts_on_what_the_drone_is_told(guarded, drone, client):
    assert push(guarded, lambda: drone.sticks == (0, 60, 0, 0), 5.0)
    assert push(guarded, lambda: drone.sticks == (0, 0, 0, 0), 0.8)
    push(guarded, lambda: False, 0.8, 0.3)
    texts = [e["text"] for e in client.log.recent() if e["kind"] == "guard"]
    assert texts == ["Held back: obstacle 0.8 m ahead"]  # once, not twenty times a second
    guarded.guard.enabled = False
    assert push(guarded, lambda: drone.sticks == (0, 60, 0, 0), 0.8)


@pytest.mark.skipif(not MODEL.exists(), reason="depth model not downloaded")
@pytest.mark.parametrize("stick", [35, 70])
def test_real_model_stops_the_simulated_drone_before_the_wall(client, drone, ports, stick):
    from autotello.drone.video import VideoReceiver

    drone.speedup = 1.0
    client.enter_sdk_mode()
    with VideoReceiver("127.0.0.1", "127.0.0.2", ports["video"]) as video:
        client.ask("streamon")
        client.wait_for_state()
        eyes = Eyes(MODEL, video, client, client.log)
        flight = FlightController(client, client.log, guard=Guard(1.0), eyes=eyes).start()
        flight.pilots = 1
        try:
            assert eventually(lambda: eyes.reading, 30)
            flight.take_off()
            assert eventually(lambda: flight.mode == "flying")
            start, trace = drone.position[0], []

            def fly():
                flight.arbiter.human("test", Sticks(ahead=stick))
                trace.append((round(float(ROOM[0] - drone.position[0]), 2), flight.guard.distance))
                return False

            eventually(fly, 14)
            left = ROOM[0] - drone.position[0]
            print(f"stick {stick}: stopped {left:.2f} m from the wall, {eyes.rate:.1f} pictures/s", trace[::60])
            assert drone.position[0] > start + 1.0, "never got going"
            assert left > 0.5
        finally:
            flight.close()
            eyes.close()


def test_range_is_capped():
    assert measure(seen_from(5.9), 0.9, 0)[0].ahead <= MAX_RANGE_M
