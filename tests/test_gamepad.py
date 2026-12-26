import pytest
from helpers import eventually
from test_web import center  # noqa: F401  (fixture)

from autotello.config import Config
from autotello.control import loop as loop_module
from autotello.control.gamepad import GamepadPilot, PadState, bindings, shape


def pad(*pressed, left=(0.0, 0.0), right=(0.0, 0.0)):
    return PadState("Test pad", left, right, frozenset(pressed))


class Hands:
    """Repeats a reading until something happens, like the poll loop does."""

    def __init__(self, pilot):
        self.pilot = pilot

    def until(self, state, check, timeout=5.0):
        def step():
            self.pilot.step(state)
            return check()

        return eventually(step, timeout)


@pytest.fixture
def hands(center):  # noqa: F811
    center.connect()
    h = Hands(GamepadPilot(center))
    h.pilot.step(pad())
    return h


def test_dead_zone_and_curve():
    assert shape((0.1, -0.11)) == (0, 0)
    assert shape((1.0, -1.0)) == (1, -1)
    x, y = shape((0.5, -0.5))
    assert 0.1 < x < 0.5 and y == -x


def test_buttons_can_be_changed_but_not_into_something_unsafe():
    assert bindings({"land": "menu"})["land"] == {"menu"}
    for bad in ({"fly": "a"}, {"land": "q"}, {"emergency": "x"}, {"land": "a"}, {"photo": []}):
        with pytest.raises(ValueError):
            bindings(bad)


def test_flight_with_the_controller(hands, center, drone):  # noqa: F811
    assert not hands.until(pad("a"), lambda: "takeoff" in drone.received, 0.6)  # too short
    hands.pilot.step(pad())
    assert hands.until(pad("a"), lambda: center.flight.mode == "flying")
    assert drone.received.count("takeoff") == 1
    assert hands.until(pad(right=(0, 1)), lambda: drone.sticks == (0, 35, 0, 0))
    assert hands.until(pad(right=(-1, 0)), lambda: drone.sticks == (-35, 0, 0, 0))
    assert hands.until(pad("rt", right=(0, 1)), lambda: drone.sticks == (0, 70, 0, 0))
    assert hands.until(pad(left=(1, 0)), lambda: drone.sticks == (0, 0, 0, 60))
    assert hands.until(pad(left=(0, -1)), lambda: drone.sticks == (0, 0, -35, 0))
    assert hands.until(pad(), lambda: drone.sticks == (0, 0, 0, 0), 1.0)
    hands.until(pad("b"), lambda: center.flight.mode == "ground")
    assert drone.landed_because == "command" and drone.received.count("land") == 1
    moves = [e for e in center.log.recent() if e["kind"] == "sticks_start"]
    assert moves and all(e["source"] == "controller" for e in moves)


def test_emergency_needs_all_three_buttons(hands, center, drone):  # noqa: F811
    hands.until(pad("a"), lambda: center.flight.mode == "flying")
    assert not hands.until(pad("lb", "x"), lambda: drone.landed_because, 0.2)
    assert hands.until(pad("lb", "rb", "x"), lambda: drone.landed_because == "emergency", 1.0)


def test_disconnect_in_flight_hovers_then_lands(hands, center, drone, monkeypatch):  # noqa: F811
    monkeypatch.setattr(loop_module, "NO_PILOT_LANDS_S", 1.0)
    center.pilot_joined()  # an open page alone must not prevent this landing
    hands.until(pad("a"), lambda: center.flight.mode == "flying")
    hands.until(pad(right=(0, 1)), lambda: drone.sticks[1] == 35)
    hands.pilot.step(None)
    assert eventually(lambda: drone.sticks == (0, 0, 0, 0), 0.3)
    assert not drone.landed_because
    assert eventually(lambda: center.flight.mode == "ground") and drone.landed_because == "command"


@pytest.mark.parametrize("rescue", ["controller", "keyboard"])
def test_taking_over_after_a_disconnect_keeps_flying(hands, center, drone, monkeypatch, rescue):  # noqa: F811
    monkeypatch.setattr(loop_module, "NO_PILOT_LANDS_S", 0.8)
    center.pilot_joined()
    hands.until(pad("a"), lambda: center.flight.mode == "flying")
    hands.pilot.step(None)
    if rescue == "controller":
        hands.pilot.step(pad())
    else:
        center.sticks("browser-1", 0, 0.5, 0, 0, False)
    assert not eventually(lambda: center.flight.mode != "flying", 1.5)


def test_unused_controller_switching_off_does_not_land(hands, center, monkeypatch):  # noqa: F811
    monkeypatch.setattr(loop_module, "NO_PILOT_LANDS_S", 0.5)
    center.pilot_joined()
    center.take_off()
    assert eventually(lambda: center.flight.mode == "flying")
    hands.pilot.step(None)
    assert not eventually(lambda: center.flight.mode != "flying", 1.2)


def test_buttons_held_while_connecting_do_nothing(center, drone):  # noqa: F811
    center.connect()
    h = Hands(GamepadPilot(center))
    assert not h.until(pad("a", "lb", "rb", "x"), lambda: {"takeoff", "emergency"} & set(drone.received), 1.3)


def test_photo_is_saved_once_per_press(hands, center, tmp_path):  # noqa: F811
    assert eventually(lambda: center.next_jpeg(0)[1])
    hands.until(pad("view"), lambda: False, 0.3)
    (photo,) = (tmp_path / "photos").iterdir()
    assert photo.stat().st_size > 5000


def test_pressing_buttons_without_a_drone_is_harmless(center):  # noqa: F811
    h = Hands(GamepadPilot(center))
    h.pilot.step(pad())
    h.pilot.step(pad("b", left=(1, 1)))
    assert "Not connected" in [e for e in center.log.recent() if e["kind"] == "refused"][0]["text"]


def test_config_accepts_buttons(tmp_path):
    from autotello.config import load

    path = tmp_path / "autotello.toml"
    path.write_text('speed = 30\n[buttons]\nland = "menu"\n')
    assert load(path) == Config(speed=30, buttons={"land": "menu"})


def test_reads_what_windows_reports():
    from autotello.control.gamepad import XInputPad

    connected = {2: (0x1000 | 0x0100 | 0x0020, 0, 255, 32767, -32768, -371, 317)}

    def get_state(slot, pointer):
        if slot not in connected:
            return 1167  # ERROR_DEVICE_NOT_CONNECTED
        p = pointer._obj.pad
        (p.buttons, p.left_trigger, p.right_trigger, p.left_x, p.left_y, p.right_x, p.right_y) = connected[slot]
        return 0

    source = XInputPad(get_state)
    state = source.read()
    assert state.pressed == {"a", "lb", "view", "rt"}
    assert state.left == (1.0, -1.0) and state.right == (-0.011, 0.01)
    assert shape(state.right) == (0, 0)  # this controller's real offset at rest
    del connected[2]
    assert source.read() is None


def test_windows_structure_sizes():
    import ctypes

    from autotello.control.gamepad import _Gamepad, _State

    assert (ctypes.sizeof(_Gamepad), ctypes.sizeof(_State)) == (12, 16)
