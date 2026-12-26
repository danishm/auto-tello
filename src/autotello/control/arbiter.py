"""Decides whose stick input reaches the drone."""

from __future__ import annotations

import time
from dataclasses import astuple, dataclass

INPUT_EXPIRES_S = 0.4  # a frozen browser tab must not keep the drone moving


@dataclass(frozen=True)
class Sticks:
    """Percent of full stick, -100..100."""

    side: int = 0  # + right
    ahead: int = 0  # + forward
    up: int = 0
    turn: int = 0  # + clockwise

    def __bool__(self) -> bool:
        return any(astuple(self))

    def describe(self) -> str:
        words = [
            ("right" if self.side > 0 else "left") if self.side else "",
            ("forward" if self.ahead > 0 else "back") if self.ahead else "",
            ("up" if self.up > 0 else "down") if self.up else "",
            ("turn right" if self.turn > 0 else "turn left") if self.turn else "",
        ]
        return " + ".join(w for w in words if w) or "hover"


HOVER = Sticks()


class Arbiter:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.source = ""  # whose input the last decision used
        self._human: dict[str, tuple[float, Sticks]] = {}

    def human(self, source: str, sticks: Sticks) -> None:
        """Latest input from one device. Must be repeated while a stick is held."""
        self._human = {**self._human, source: (self._clock(), sticks)}

    def forget(self, source: str) -> None:
        self._human = {k: v for k, v in self._human.items() if k != source}

    def decide(self) -> Sticks:
        """The newest live input that asks for movement, otherwise hover."""
        now = self._clock()
        live = [
            (when, source, sticks)
            for source, (when, sticks) in self._human.items()
            if sticks and now - when <= INPUT_EXPIRES_S
        ]
        if not live:
            return HOVER
        _, self.source, sticks = max(live, key=lambda item: item[0])
        return sticks
