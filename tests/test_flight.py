import pytest
from helpers import eventually

from autotello.control import loop as loop_module
from autotello.control.arbiter import HOVER, INPUT_EXPIRES_S, Arbiter, Sticks
from autotello.control.loop import FlightController, Refused

FORWARD = Sticks(ahead=60)


class Holder:
    """Keeps repeating an input, like a browser with a key held down."""

    def __init__(self, flight, sticks):
        self.flight, self.sticks = flight, sticks

    def until(self, check, timeout=5.0):
        def step():
            self.flight.arbiter.human("test", self.sticks)
            return check()

        return eventually(step, timeout)


@pytest.fixture
def flight(client):
    client.enter_sdk_mode()
    assert client.wait_for_state()
    f = FlightController(client, client.log)
    f.pilots = 1
    f.start()
    yield f
    f.close()


def airborne(flight):
    flight.take_off()
    assert eventually(lambda: flight.mode == "flying")


def texts(client, kind):
    return [e["text"] for e in client.log.recent() if e["kind"] == kind]


def test_arbiter_uses_newest_live_input():
    now = [0.0]
    a = Arbiter(lambda: now[0])
    assert a.decide() == HOVER
    a.human("pad", FORWARD)
    now[0] = 0.1
    a.human("browser", Sticks(turn=10))
    assert a.decide() == Sticks(turn=10)
    a.human("browser", HOVER)  # an idle device must not mask one in use
    assert a.decide() == FORWARD
    now[0] = 0.01 + INPUT_EXPIRES_S
    assert a.decide() == HOVER


def test_flies_then_hovers_when_input_stops(flight, drone):
    airborne(flight)
    start = drone.position[0]
    assert Holder(flight, FORWARD).until(lambda: drone.position[0] > start + 0.5)
    assert eventually(lambda: drone.sticks == (0, 0, 0, 0), 1.0)
    flight.land()
    assert eventually(lambda: flight.mode == "ground") and drone.mode == "ground"


def test_a_movement_is_one_log_entry(flight, client, drone):
    airborne(flight)
    Holder(flight, FORWARD).until(lambda: drone.sticks == (0, 60, 0, 0))
    Holder(flight, FORWARD).until(lambda: False, 0.3)
    assert eventually(lambda: [e for e in client.log.recent() if e["kind"] == "sticks_end"])
    assert len([e for e in client.log.recent() if e["kind"] == "sticks_start"]) == 1


def test_takeoff_refused_on_low_battery_and_lands_when_critical(flight, client, drone):
    drone.battery = 19
    assert eventually(lambda: client.state.bat == 19)
    with pytest.raises(Refused, match="19%"):
        flight.take_off()
    assert "takeoff" not in drone.received
    drone.battery = 50
    assert eventually(lambda: client.state.bat == 50)
    airborne(flight)
    drone.battery = 10
    assert eventually(lambda: flight.mode == "ground") and drone.landed_because == "command"


def test_takeoff_refused_without_telemetry(flight, client, monkeypatch):
    monkeypatch.setattr(type(client), "state_is_fresh", False)
    with pytest.raises(Refused, match="telemetry"):
        flight.take_off()


@pytest.mark.parametrize("reply, verdict", [("error", 0.6), ("error Motor stop", 30.0)])
def test_takeoff_refused_by_drone_returns_to_ground(flight, client, drone, monkeypatch, reply, verdict):
    """A bare error is believed after a while on the ground, a detailed one at once."""
    monkeypatch.setattr(loop_module, "TAKEOFF_VERDICT_S", verdict)
    drone.refuse_takeoff = reply
    flight.take_off()
    assert eventually(lambda: flight.mode == "ground", 3.0) and drone.mode == "ground"
    assert any("did not take off" in t and reply in t for t in texts(client, "warning"))


def test_stray_error_does_not_cancel_a_real_takeoff(flight, client, drone):
    drone.speedup = 2.0
    drone.stray_error = True
    airborne(flight)
    assert "land" not in drone.received and drone.position[2] > 0.5
    assert not texts(client, "warning")
    assert Holder(flight, FORWARD).until(lambda: drone.sticks == (0, 60, 0, 0))


def test_land_interrupts_takeoff(flight, drone):
    drone.speedup = 2.0
    flight.take_off()
    assert eventually(lambda: drone.mode == "taking_off")
    flight.land()
    assert eventually(lambda: drone.landed_because == "command", 1.0)
    assert eventually(lambda: flight.mode == "ground" and drone.mode == "ground")


def test_lost_takeoff_reply_still_gives_control(flight, drone, monkeypatch):
    monkeypatch.setattr(loop_module, "TAKEOFF_ASSUMED_S", 0.5)
    drone.mute = True
    airborne(flight)


def test_lost_land_reply_is_settled_by_telemetry(flight, drone):
    airborne(flight)
    drone.mute = True
    flight.land()
    assert eventually(lambda: flight.mode == "ground") and drone.mode == "ground"


def test_lands_when_nobody_is_at_the_controls(flight, client, monkeypatch):
    monkeypatch.setattr(loop_module, "NO_PILOT_LANDS_S", 1.5)
    airborne(flight)
    flight.pilots = 0
    assert eventually(lambda: flight.mode == "ground")
    assert "No one at the controls: landing" in texts(client, "warning")


def test_emergency_cuts_motors_at_once(flight, drone):
    airborne(flight)
    flight.emergency()
    assert eventually(lambda: drone.landed_because == "emergency", 0.5)
    assert flight.mode == "ground" and drone.received.count("emergency") >= 1


def test_loop_survives_a_bug_and_hovers(flight, drone, monkeypatch):
    airborne(flight)
    real = flight.arbiter.decide
    monkeypatch.setattr(flight.arbiter, "decide", lambda: 1 / 0)
    drone.received.clear()
    assert eventually(lambda: "rc 0 0 0 0" in drone.received)
    monkeypatch.setattr(flight.arbiter, "decide", real)
    assert Holder(flight, FORWARD).until(lambda: drone.sticks == (0, 60, 0, 0))


def test_reconnecting_to_a_flying_drone_takes_control(client, drone):
    client.enter_sdk_mode()
    client.ask("takeoff")
    assert eventually(lambda: client.state.h > 50)
    assert FlightController(client, client.log).mode == "flying"
