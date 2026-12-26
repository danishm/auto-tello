"""Stage 0: can this laptop reach the Tello? The motors never start.

    .venv\\Scripts\\python scripts\\probe_wifi.py

Without a second Wi-Fi adapter, this moves the main Wi-Fi to the Tello and back,
so there is no internet for up to a minute.
Results go to reports/ so they can be read after the internet is back.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
import urllib.request
from datetime import datetime

import cv2

from autotello.config import ROOT, load
from autotello.drone.client import CommandError
from autotello.session import Session


def internet_works() -> bool:
    try:
        url = "http://www.msftconnecttest.com/connecttest.txt"
        with urllib.request.urlopen(url, timeout=5) as answer:
            return answer.read() == b"Microsoft Connect Test"
    except OSError:
        return False


def attempt(client, command: str) -> str:
    try:
        return client.ask(command, timeout=4)
    except CommandError as error:
        return f"FAILED: {error}"


def main() -> int:
    folder = ROOT / "reports"
    folder.mkdir(exist_ok=True)
    stem = f"probe-{datetime.now():%Y%m%d-%H%M%S}"
    result: dict = {"notes": []}

    def say(text: str) -> None:
        print(text, flush=True)
        result["notes"].append(text)

    result["internet_before"] = internet_works()
    session = Session(load(), say=say)
    started = time.monotonic()
    try:
        session.open()
        client = session.client
        result["seconds_to_connect"] = round(time.monotonic() - started, 1)
        result["mode"] = session.link.mode
        result["local_ip"] = session.link.local_ip
        result["internet_during"] = internet_works()
        result["battery"] = attempt(client, "battery?")
        result["sdk"] = attempt(client, "sdk?")

        # rc is never acknowledged, so look for an "unknown command" complaint instead.
        client.rc(0, 0, 0, 0)
        time.sleep(0.5)
        complaints = [e["text"] for e in client.log.recent() if e["kind"] == "unexpected"]
        result["rc"] = f"FAILED: {complaints}" if complaints else "no complaint"

        state = client.wait_for_state(5)
        result["telemetry"] = vars(state) if state else "FAILED: nothing on UDP 8890 (firewall?)"

        result["streamon"] = attempt(client, "streamon")
        say("Receiving video for 10 seconds")
        time.sleep(10)
        count, image, _ = session.video.latest()
        result["video"] = {
            "packets": session.video.packets,
            "frames": count,
            "decode_errors": session.video.decode_errors,
            "size": list(image.shape[1::-1]) if image is not None else None,
        }
        if image is not None:
            cv2.imwrite(str(folder / f"{stem}.jpg"), image)
        attempt(client, "streamoff")
        result["link_held"] = session.links.wlan.connection(session.link.guid) is not None
    except Exception as error:
        result["error"] = f"{type(error).__name__}: {error}"
        result["traceback"] = traceback.format_exc()
        say(result["error"])
    finally:
        result["home_wifi_restored"] = session.close()
        time.sleep(3)
        result["internet_after"] = internet_works()

    ok = "error" not in result and bool(result["video"]["frames"])
    result["ok"] = ok
    path = folder / f"{stem}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("notes", "traceback")}, indent=2))
    print(f"\nReport: {path}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
