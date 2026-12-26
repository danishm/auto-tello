"""`doctor` reads the drone's own fault flags; `calibrate` recalibrates its motion sensor."""

from __future__ import annotations

import json
import time
from datetime import datetime

from .config import ROOT, Config
from .drone.binary import ACTIVATION, VERSION, BinaryClient
from .session import Session

MIN_CALIBRATION_BATTERY = 50
RESTART = "Switch the drone off and on again, then retry straight away."
CALIBRATE = "python -m autotello calibrate"


def _join(config: Config, use_wifi: bool) -> tuple[Session, BinaryClient]:
    session = Session(config, use_wifi=use_wifi, sdk=False).open()
    try:
        client = BinaryClient(
            session.local_ip, config.drone_ip, config.command_port, config.local_command_port
        )
        if not client.connect():
            client.close()
            raise RuntimeError(f"The drone did not answer. {RESTART}")
    except BaseException:
        session.close()
        raise
    return session, client


def _save(name: str, result: dict) -> None:
    folder = ROOT / "reports"
    folder.mkdir(exist_ok=True)
    path = folder / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Report: {path}")


def verdict(flight: list[dict]) -> str:
    if not flight:
        return f"The drone sent no status. {RESTART}"
    recent = flight[len(flight) // 2 :]  # the first moments after power-up don't count
    stuck = [k for k in recent[-1] if isinstance(recent[-1][k], int) and all(s[k] for s in recent)]
    if "imu" in stuck:
        return (
            "SENSOR ERROR: the drone cannot trust its motion sensor, so it refuses to fly. "
            f"Calibrating may fix this: {CALIBRATE}"
        )
    faults = [k for k in ("pressure", "power", "gravity", "too_hot", "battery_very_low") if k in stuck]
    if faults:
        return f"The drone reports: {', '.join(faults)}. The motion sensor itself looks fine."
    return "The drone reports no fault that would explain a refused take-off."


def doctor(config: Config, use_wifi: bool, seconds: float = 8.0) -> int:
    result: dict = {}
    try:
        session, client = _join(config, use_wifi)
        try:
            print("Reading the drone's status. Leave it still and level.", flush=True)
            for name, command in (("version", VERSION), ("activation", ACTIVATION)):
                reply = client.query(command)
                result[name] = reply.hex(" ") if reply else None
            time.sleep(seconds)
            result["messages"] = len(client.flight)
            result["first"], result["last"] = client.flight[:1], client.flight[-1:]
            result["always_on"] = [
                k for k in (client.flight or [{}])[0] if all(s[k] for s in client.flight)
            ]
            result["other"] = {f"0x{k:04x}": v.hex(" ") for k, v in client.other.items()}
            result["verdict"] = verdict(client.flight)
        finally:
            client.close()
            result["home_wifi_restored"] = session.close()
    except Exception as error:
        result["verdict"] = f"{type(error).__name__}: {error}"
    print(f"\n{result['verdict']}\n")
    _save("doctor", result)
    return 0


POSITIONS = """
Take the PROPELLERS OFF first, and have a flat, level table ready.
The drone wants to be held still in six positions, in any order:

  1. belly down (just standing)     4. nose down
  2. right side down                5. nose up
  3. left side down                 6. upside down

Its light guides you: steady yellow = keep holding still,
fast green blinking = accepted, go to the next position.
"""


def calibrate(config: Config, use_wifi: bool, timeout: float = 300.0, ask=input) -> int:
    print(POSITIONS)
    if ask("Propellers off, drone standing on the table? Type yes to start: ").strip().lower() != "yes":
        print("Nothing was changed.")
        return 1
    result: dict = {"done": False}
    try:
        session, client = _join(config, use_wifi)
        try:
            time.sleep(1.0)
            battery = client.flight[-1]["battery_percent"] if client.flight else None
            result["battery"] = battery
            if battery is None:
                raise RuntimeError(f"No status from the drone. {RESTART}")
            if battery < MIN_CALIBRATION_BATTERY:
                raise RuntimeError(f"Battery at {battery}%. Charge to {MIN_CALIBRATION_BATTERY}% first.")
            client.start_calibration()
            print("Started. Leave it standing until the light blinks green fast.", flush=True)
            shown, deadline = None, time.monotonic() + timeout
            while time.monotonic() < deadline:
                now = client.calibration
                if now and now.steps != shown:
                    shown = now.steps
                    print(f"  {now.steps} of 6 positions accepted", flush=True)
                if now and now.percent >= 100:
                    result["done"] = True
                    break
                time.sleep(0.1)
            result["steps"] = shown
        finally:
            client.close()
            result["home_wifi_restored"] = session.close()
    except KeyboardInterrupt:
        result["error"] = "stopped by you"
    except Exception as error:
        result["error"] = f"{type(error).__name__}: {error}"
    if result["done"]:
        print("\nCalibration complete. Now switch the drone OFF AND ON: it needs a restart.")
        print("Then check it with: python -m autotello doctor")
    else:
        print(f"\nNot completed: {result.get('error', 'ran out of time')}. {RESTART}")
    _save("calibrate", result)
    return 0 if result["done"] else 1
