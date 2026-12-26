"""Flying with an Xbox (or similar) controller, read here rather than in the browser.

Left stick: climb, sink, turn. Right stick: move. Buttons can be changed in autotello.toml:

    [buttons]
    land = "menu"
    emergency = ["lb", "rb", "x"]   # several = all together
"""

from __future__ import annotations

import ctypes
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from collections.abc import Callable

from .loop import CONTROLLER, GROUND, Refused

if TYPE_CHECKING:
    from ..app import ControlCenter

POLL_S = 0.015
DEAD_ZONE = 0.12  # sticks never rest at exactly zero
CURVE = 1.6  # above 1 = finer control near the centre
TAKEOFF_HOLD_S = 1.0

BUTTONS = {  # our name: (XInput bit, what the page calls it)
    "a": (0x1000, "A"),
    "b": (0x2000, "B"),
    "x": (0x4000, "X"),
    "y": (0x8000, "Y"),
    "lb": (0x0100, "LB"),
    "rb": (0x0200, "RB"),
    "view": (0x0020, "View"),
    "menu": (0x0010, "Menu"),
    "ls": (0x0040, "Left stick press"),
    "rs": (0x0080, "Right stick press"),
    "up": (0x0001, "D-pad up"),
    "down": (0x0002, "D-pad down"),
    "left": (0x0004, "D-pad left"),
    "right": (0x0008, "D-pad right"),
}
LABELS = {name: label for name, (_, label) in BUTTONS.items()} | {"lt": "LT", "rt": "RT"}
DEFAULTS = {
    "takeoff": ["a"],
    "land": ["b"],
    "boost": ["rt"],
    "photo": ["view"],
    "guard": ["y"],
    "emergency": ["lb", "rb", "x"],
}
MEANINGS = {
    "takeoff": "take off (hold)",
    "land": "land",
    "boost": "faster",
    "photo": "photo",
    "guard": "guard on/off",
    "emergency": "cut motors",
}


@dataclass(frozen=True)
class PadState:
    """Axes from -1 to 1, up and right positive."""

    name: str
    left: tuple[float, float] = (0.0, 0.0)
    right: tuple[float, float] = (0.0, 0.0)
    pressed: frozenset[str] = frozenset()


def bindings(changes: dict[str, str | list[str]]) -> dict[str, frozenset[str]]:
    result = {action: frozenset(keys) for action, keys in DEFAULTS.items()}
    for action, keys in changes.items():
        chosen = frozenset([keys] if isinstance(keys, str) else keys)
        if action not in DEFAULTS:
            raise ValueError(f"[buttons] unknown action '{action}'. Use: {', '.join(DEFAULTS)}")
        if not chosen or chosen - set(LABELS):
            raise ValueError(f"[buttons] {action}: use {', '.join(LABELS)}")
        result[action] = chosen
    if len(result["emergency"]) < 2:
        raise ValueError("[buttons] emergency must be at least two buttons pressed together")
    if len(set(result.values())) < len(result):
        raise ValueError("[buttons] two actions use the same button")
    return result


def shape(stick: tuple[float, float]) -> tuple[float, float]:
    """Apply the dead zone and the response curve, per axis."""

    def axis(value: float) -> float:
        size = max(0.0, min(1.0, (abs(value) - DEAD_ZONE) / (1 - DEAD_ZONE)))
        return size**CURVE * (1 if value > 0 else -1)

    return axis(stick[0]), axis(stick[1])


class GamepadPilot:
    """Turns controller readings into flight. `step` is called at every poll."""

    def __init__(self, center: ControlCenter, clock=time.monotonic):
        self.center, self._clock = center, clock
        self._keys = bindings(center.config.buttons)
        self._present = False
        self._active: frozenset[str] = frozenset()
        self._takeoff_since: float | None = None
        self._moving = False

    def step(self, pad: PadState | None) -> None:
        if (pad is not None) != self._present:
            self._change(pad)
        if not pad:
            return
        active = frozenset(a for a, keys in self._keys.items() if keys <= pad.pressed)
        if "emergency" in active:  # its buttons may double as others
            active = frozenset({"emergency"})
        fresh, self._active = active - self._active, active
        for action, do in (
            ("emergency", self.center.emergency),
            ("land", self.center.land),
            ("photo", self.center.photo),
            ("guard", self.center.toggle_guard),
        ):
            if action in fresh:
                self._try(do)
        self._hold_takeoff("takeoff" in active)
        self._fly(pad, "boost" in active)
        self.center.pad = {
            "name": pad.name,
            "left": pad.left,
            "right": pad.right,
            "buttons": [
                (" + ".join(LABELS[k] for k in LABELS if k in keys), MEANINGS[a], a in active)
                for a, keys in self._keys.items()
            ],
        }

    def _hold_takeoff(self, held: bool) -> None:
        now = self._clock()
        if not held:
            self._takeoff_since = None
        elif self._takeoff_since is None:
            self._takeoff_since = now
        elif now - self._takeoff_since >= TAKEOFF_HOLD_S:
            self._takeoff_since = float("inf")  # once per press
            flight = self.center.flight
            if not flight or flight.mode == GROUND:
                self._try(self.center.take_off)

    def _fly(self, pad: PadState, boost: bool) -> None:
        turn, up = shape(pad.left)
        side, ahead = shape(pad.right)
        moving = any((turn, up, side, ahead))
        if moving or self._moving:
            self.center.sticks(CONTROLLER, side, ahead, up, turn, boost)
        self._moving = moving

    def _change(self, pad: PadState | None) -> None:
        self._present = pad is not None
        flight = self.center.flight
        if pad:
            # Whatever is already held down on arrival must not trigger anything.
            self._active = frozenset(a for a, keys in self._keys.items() if keys <= pad.pressed)
            self._takeoff_since = float("inf") if "takeoff" in self._active else None
            self.center.pilot_joined()
            if flight:
                flight.controller_back()
            self.center.log.emit("note", text=f"Controller connected: {pad.name}")
        else:
            self._moving = False
            self.center.pad = None
            self.center.pilot_left(CONTROLLER)
            if flight:
                flight.controller_lost()
            self.center.log.emit("note", text="Controller disconnected")

    def _try(self, action: Callable[[str], object]) -> None:
        try:
            action(CONTROLLER)
        except Refused as error:
            self.center.log.emit("refused", text=str(error))
        except Exception as error:
            self.center.log.emit("warning", text=str(error) or type(error).__name__)


class _Gamepad(ctypes.Structure):
    _fields_ = [
        ("buttons", ctypes.c_uint16),
        ("left_trigger", ctypes.c_uint8),
        ("right_trigger", ctypes.c_uint8),
        ("left_x", ctypes.c_int16),
        ("left_y", ctypes.c_int16),
        ("right_x", ctypes.c_int16),
        ("right_y", ctypes.c_int16),
    ]


class _State(ctypes.Structure):
    _fields_ = [("packet", ctypes.c_uint32), ("pad", _Gamepad)]


class XInputPad:
    """The first connected Xbox-compatible controller, straight from Windows.

    Not SDL/pygame: over Bluetooth it found the controller but only ever read zeros.
    """

    def __init__(self, get_state=None):
        self._get_state = get_state or ctypes.WinDLL("xinput1_4").XInputGetState
        self._slot: int | None = None
        self._next_look = 0.0

    def _state(self, slot: int) -> _Gamepad | None:
        state = _State()
        return state.pad if self._get_state(slot, ctypes.byref(state)) == 0 else None

    def read(self) -> PadState | None:
        pad = self._state(self._slot) if self._slot is not None else None
        if not pad:
            self._slot = None
            now = time.monotonic()
            if now < self._next_look:  # asking about empty slots is slow
                return None
            self._next_look = now + 0.5
            for slot in range(4):
                if pad := self._state(slot):
                    self._slot = slot
                    break
            else:
                return None

        def axis(value: int) -> float:
            return round(max(-1.0, value / 32767), 3)

        pressed = {name for name, (bit, _) in BUTTONS.items() if pad.buttons & bit}
        pressed |= {"lt"} if pad.left_trigger > 100 else set()
        pressed |= {"rt"} if pad.right_trigger > 100 else set()
        return PadState(
            "Xbox controller",
            (axis(pad.left_x), axis(pad.left_y)),
            (axis(pad.right_x), axis(pad.right_y)),
            frozenset(pressed),
        )


def start_gamepad(center: ControlCenter) -> None:
    pilot = GamepadPilot(center)  # here, so a mistake in [buttons] stops the start-up

    def run() -> None:
        try:
            pad = XInputPad()
        except Exception as error:
            center.log.emit("warning", text=f"Controllers unavailable: {error}")
            return
        failing = False
        while True:
            try:
                pilot.step(pad.read())
                failing = False
            except Exception as error:  # keep trying: this may be the only way to fly
                if not failing:
                    center.log.emit("warning", text=f"Controller problem: {error}")
                failing = True
            time.sleep(POLL_S)

    threading.Thread(target=run, name="gamepad", daemon=True).start()
