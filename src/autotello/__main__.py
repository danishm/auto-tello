"""Command line.

    python -m autotello [--sim]             the control center
    python -m autotello link-test [--sim]   connect and disconnect repeatedly, without flying
    python -m autotello doctor [--sim]      why won't it take off? Reads the drone's fault flags
    python -m autotello calibrate [--sim]   recalibrate the drone's motion sensor
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import threading
import time
import webbrowser
from dataclasses import replace
from datetime import datetime

from .config import ROOT, Config, load
from .session import Session


def simulated(config: Config):
    """A running fake drone and the settings to reach it."""
    from .sim.fake_tello import FakeTello

    return FakeTello(), replace(config, drone_ip="127.0.0.2", local_ip="127.0.0.1")


def control_center(simulate: bool, open_browser: bool) -> int:
    import uvicorn

    from .app import ControlCenter
    from .control.gamepad import start_gamepad
    from .web.server import create_app

    config = load()
    drone = None
    if simulate:
        drone, config = simulated(config)
    url = f"http://127.0.0.1:{config.web_port}"
    try:
        listener = socket.create_server(("127.0.0.1", config.web_port))
    except OSError:
        print(f"Port {config.web_port} is in use. Is AutoTello already running? Try {url}")
        return 1
    try:
        center = ControlCenter(config, use_wifi=not simulate)
        start_gamepad(center)
        app = create_app(center)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
        )
        print(f"AutoTello{' (simulated drone)' if simulate else ''}: {url}")
        print("Ctrl+C lands the drone if needed, disconnects and quits.", flush=True)
        if open_browser:
            threading.Timer(0.5, webbrowser.open, [url]).start()
        with contextlib.suppress(KeyboardInterrupt):
            server.run(sockets=[listener])
    finally:
        if drone:
            drone.close()
    return 0


def check_up(command: str, simulate: bool) -> int:
    from . import doctor

    config, drone = load(), None
    if simulate:
        drone, config = simulated(config)
        drone.imu_fault = True
    try:
        return getattr(doctor, command)(config, not simulate)
    finally:
        if drone:
            drone.close()


def link_test(rounds: int, simulate: bool, hold: float, crash: bool) -> int:
    config = load()
    drone = None
    if simulate:
        drone, config = simulated(config)
    results = []
    try:
        for number in range(1, rounds + 1):
            print(f"\nRound {number} of {rounds}")
            entry: dict = {"round": number}
            started = time.monotonic()
            session = Session(config, use_wifi=not simulate)
            try:
                session.open()
                entry["connect_seconds"] = round(time.monotonic() - started, 1)
                entry["mode"] = session.link.mode if session.link else "simulator"
                asked = time.monotonic()
                session.client.ask("streamon")
                time.sleep(hold)
                if crash:
                    print("Crashing on purpose. Home Wi-Fi should return within a minute.", flush=True)
                    os.kill(os.getpid(), signal.SIGTERM)  # on Windows: ends at once, no clean-up
                state = session.client.state if session.client.state_is_fresh else None
                entry["battery"] = state.bat if state else None
                entry["temperature"] = state.temph if state else None
                video = session.video
                entry["frames"] = video.frames
                if video.first_frame_at:
                    # Joining mid-stream always costs a few errors; later ones mean lost packets.
                    playing = time.monotonic() - video.first_frame_at
                    entry["first_frame_seconds"] = round(video.first_frame_at - asked, 2)
                    entry["fps"] = round(video.frames / playing, 1)
                    entry["errors_while_playing"] = video.decode_errors - video.errors_before_first_frame
            except Exception as error:
                entry["error"] = str(error)
            finally:
                entry["home_wifi_restored"] = session.close()
            entry["ok"] = bool(
                "error" not in entry
                and entry["home_wifi_restored"]
                and entry["battery"] is not None
                and entry["frames"]
            )
            print(entry)
            results.append(entry)
    finally:
        if drone:
            drone.close()
    folder = ROOT / "reports"
    folder.mkdir(exist_ok=True)
    path = folder / f"link-test-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    good = sum(r["ok"] for r in results)
    print(f"\n{good} of {rounds} rounds passed. Report: {path}")
    return 0 if good == rounds else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="autotello")
    commands = parser.add_subparsers(dest="command")
    test = commands.add_parser("link-test", help="connect and disconnect repeatedly; never flies")
    test.add_argument("--rounds", type=int, default=5)
    test.add_argument("--hold", type=float, default=5.0, help="seconds to stay connected")
    test.add_argument("--sim", action="store_true", help="use the simulated drone, no Wi-Fi")
    test.add_argument("--crash", action="store_true", help="die while connected, to test recovery")
    for name, text in (("doctor", "read the drone's fault flags"), ("calibrate", "recalibrate its motion sensor")):
        commands.add_parser(name, help=text).add_argument("--sim", action="store_true", help="simulated drone")
    parser.add_argument("--no-browser", action="store_true", help="don't open the page")
    parser.add_argument("--sim", dest="center_sim", action="store_true", help="simulated drone")
    options = parser.parse_args()
    if options.command is None:
        return control_center(options.center_sim, not options.no_browser)
    if options.command in ("doctor", "calibrate"):
        return check_up(options.command, options.sim)
    return link_test(options.rounds, options.sim, options.hold, options.crash)


if __name__ == "__main__":
    raise SystemExit(main())
