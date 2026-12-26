"""Parsing of the Tello's telemetry string (about 10 per second on UDP 8890)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DroneState:
    pitch: int = 0  # degrees
    roll: int = 0
    yaw: int = 0  # degrees, -180..180, zero at power-on heading
    vgx: int = 0  # speed, as reported by the drone
    vgy: int = 0
    vgz: int = 0
    templ: int = 0  # degrees C
    temph: int = 0
    tof: int = 0  # cm, downward distance sensor
    h: int = 0  # cm above takeoff point
    bat: int = 0  # percent
    baro: float = 0.0  # m
    time: int = 0  # s, motor-on time
    agx: float = 0.0
    agy: float = 0.0
    agz: float = 0.0
    extra: dict[str, str] = field(default_factory=dict)  # keys other firmware adds


_TYPES = {
    name: (float if kind == "float" else int)
    for name, kind in DroneState.__annotations__.items()
    if name != "extra"
}


def parse_state(data: bytes) -> DroneState | None:
    """Parse one telemetry packet, or return None if it isn't one."""
    known: dict[str, float | int] = {}
    extra: dict[str, str] = {}
    for part in data.decode("ascii", "ignore").strip().split(";"):
        key, sep, value = part.partition(":")
        if not sep:
            continue
        if key in _TYPES:
            try:
                number = float(value)
            except ValueError:
                return None
            known[key] = number if _TYPES[key] is float else int(number)
        else:
            extra[key] = value
    if "bat" not in known:
        return None
    return DroneState(**known, extra=extra)
