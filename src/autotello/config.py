"""Settings, read from an optional `autotello.toml` in the project root."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(os.environ.get("AUTOTELLO_HOME", Path(__file__).resolve().parents[2]))


@dataclass
class Config:
    # Wi-Fi
    ssid: str = ""  # exact name; empty = remember the first TELLO-* network found
    wifi_password: str = ""  # only if you set one in the Tello app
    link_mode: str = "auto"  # auto | dedicated | switch

    # Drone addresses
    drone_ip: str = "192.168.10.1"
    local_ip: str = ""  # empty = the Tello interface's own address
    command_port: int = 8889
    local_command_port: int = 8889
    state_port: int = 8890
    video_port: int = 11111

    # Flying (percent of full stick)
    speed: int = 35  # normal limit, for indoors
    boost_speed: int = 70  # while boost is held
    turn_speed: int = 60

    # Obstacle guard
    guard: bool = True  # on at start; can be switched while flying
    guard_stop_m: float = 1.0  # no forward flight closer than this

    # Controller buttons that differ from the defaults, e.g. {"land": "menu"}; see control/gamepad.py
    buttons: dict[str, str | list[str]] = field(default_factory=dict)

    # Control center
    web_port: int = 8000

    @property
    def depth_model(self) -> Path:
        return ROOT / "models" / "depth-anything-v2-small.onnx"

    @property
    def state_dir(self) -> Path:
        return ROOT / ".state"


def load(path: Path | None = None) -> Config:
    path = path or ROOT / "autotello.toml"
    if not path.exists():
        return Config()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {f.name for f in fields(Config)}
    if unknown:
        raise ValueError(f"{path.name}: unknown setting(s): {', '.join(sorted(unknown))}")
    config = Config(**data)
    if config.link_mode not in ("auto", "dedicated", "switch"):
        raise ValueError(f"{path.name}: link_mode must be auto, dedicated or switch")
    return config
