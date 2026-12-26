"""The control center's state and actions, independent of the web layer."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import astuple
from pathlib import Path

import cv2

from .config import ROOT, Config
from .control.arbiter import Sticks
from .control.loop import GROUND, FlightController, Refused, wait_until_down
from .events import EventLog
from .perception.eyes import Eyes, paint
from .perception.guard import Guard
from .recorder import FlightRecorder
from .session import Session


class ControlCenter:
    def __init__(self, config: Config, use_wifi: bool = True, guard: bool = True):
        self.config, self.use_wifi, self.guard = config, use_wifi, guard
        self.log = EventLog()
        self.status = "disconnected"  # disconnected | connecting | connected | disconnecting
        self.session: Session | None = None
        self.flight: FlightController | None = None
        self.recorder: FlightRecorder | None = None
        self.eyes: Eyes | None = None
        self._pilots = 0
        self.pad: dict | None = None  # what the page shows about the controller
        self._change = threading.Lock()  # held while connecting or disconnecting
        self._signal = (0.0, None)
        self._jpeg_lock = threading.Lock()
        self._jpeg: tuple[int, bytes] = (0, b"")

    # -- connection -------------------------------------------------------

    def connect(self) -> None:
        if not self._change.acquire(blocking=False):
            raise Refused("Already connecting or disconnecting.")
        try:
            if self.session:
                return
            self.status = "connecting"
            session = Session(
                self.config,
                self.log,
                say=lambda text: self.log.emit("note", text=text),
                use_wifi=self.use_wifi,
                guard=self.guard,
            ).open()
            session.client.send("streamon")
            session.client.wait_for_state(3.0)
            self.recorder = FlightRecorder(ROOT / "flights", self.log, session.client, session.video)
            guard = self._start_eyes(session)
            flight = FlightController(session.client, self.log, guard=guard, eyes=self.eyes)
            flight.pilots = self._pilots
            self._jpeg = (0, b"")
            self.session, self.flight = session, flight.start()
            self.status = "connected"
            self.log.emit("note", text="Connected to the drone")
        except Exception:
            self.status = "disconnected"
            if self.eyes:
                self.eyes.close()
                self.eyes = None
            raise
        finally:
            self._change.release()

    def _start_eyes(self, session: Session) -> Guard | None:
        if not self.config.depth_model.exists():
            self.log.emit("warning", text="No obstacle guard: run scripts\\setup.ps1 to download its model")
            return None
        self.eyes = Eyes(self.config.depth_model, session.video, session.client, self.log)
        guard = Guard(self.config.guard_stop_m)
        guard.enabled = self.config.guard
        return guard

    def toggle_guard(self, source: str = "you") -> None:
        guard = self._flying().guard
        if not guard:
            raise Refused("The obstacle guard is not installed.")
        guard.enabled = not guard.enabled
        self.log.emit("guard_switch", source=source, text=f"Obstacle guard {'on' if guard.enabled else 'OFF'}")

    def disconnect(self, force: bool = False) -> None:
        if not force and self.flight and self.flight.mode != GROUND:
            raise Refused("Land first, then disconnect.")
        if not self._change.acquire(blocking=False):
            raise Refused("Already connecting or disconnecting.")
        try:
            if not self.session:
                return
            self.status = "disconnecting"
            session, flight, recorder = self.session, self.flight, self.recorder
            self.session = self.flight = self.recorder = None
            if flight:
                flight.close()
            if recorder:
                recorder.close()
            if self.eyes:
                self.eyes.close()
                self.eyes = None
            if session.close():
                self.log.emit("note", text="Disconnected")
            else:
                self.log.emit("warning", text="Could not restore home Wi-Fi. Pick it from the Wi-Fi menu.")
        finally:
            self.status = "disconnected"
            self._change.release()

    def shutdown(self) -> None:
        """Land if needed, then leave. Used when the program is asked to stop."""
        with self._change:  # let a connection attempt in progress finish
            flight = self.flight
        if flight and flight.mode != GROUND:
            flight.land("safety")
            if not wait_until_down(flight, 15.0):
                self.log.emit("warning", text="Landing was not confirmed")
        self.disconnect(force=True)

    # -- flying -----------------------------------------------------------

    def _flying(self) -> FlightController:
        if not self.flight:
            raise Refused("Not connected to the drone.")
        return self.flight

    def take_off(self, source: str = "you") -> None:
        self._flying().take_off(source)

    def land(self, source: str = "you") -> None:
        self._flying().land(source)

    def emergency(self, source: str = "you") -> None:
        self._flying().emergency(source)

    def photo(self, source: str = "you") -> Path:
        session = self.session
        _, image, age = session.video.latest() if session and session.video else (0, None, 0.0)
        if image is None or age > 1.0:
            raise Refused("No live picture to save.")
        now = time.time()
        name = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{int(now * 1000) % 1000:03d}.jpg"
        path = ROOT / "photos" / name
        path.parent.mkdir(exist_ok=True)
        ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if not ok:
            raise RuntimeError("Could not encode the photo.")
        path.write_bytes(data.tobytes())  # cv2.imwrite can't handle every Windows path
        self.log.emit("photo", source=source, text=f"photos/{name}")
        return path

    def sticks(self, source: str, side: float, ahead: float, up: float, turn: float, boost: bool) -> None:
        """Axes from -1 to 1. Ignored when not connected."""
        flight = self.flight
        if not flight:
            return
        c = self.config
        limit = c.boost_speed if boost else c.speed

        def scaled(value: float, top: int) -> int:
            value = float(value)
            return round(max(-1.0, min(1.0, value)) * top) if math.isfinite(value) else 0

        flight.arbiter.human(
            source, Sticks(scaled(side, limit), scaled(ahead, limit), scaled(up, limit), scaled(turn, c.turn_speed))
        )

    def pilot_joined(self) -> None:
        self._count_pilots(1)

    def pilot_left(self, source: str) -> None:
        if self.flight:
            self.flight.arbiter.forget(source)
        self._count_pilots(-1)

    def _count_pilots(self, change: int) -> None:
        self._pilots += change
        if self.flight:
            self.flight.pilots = self._pilots

    # -- what the page shows ----------------------------------------------

    def _wifi_signal(self) -> int | None:
        when, value = self._signal
        session = self.session
        if session and session.link and session.links and time.monotonic() - when > 1.0:
            connection = session.links.wlan.connection(session.link.guid)
            value = connection.signal if connection else 0
            self._signal = (time.monotonic(), value)
        return value if session and session.link else None

    def snapshot(self) -> dict:
        session, flight = self.session, self.flight
        data: dict = {"status": self.status, "simulated": not self.use_wifi, "pad": self.pad}
        if not session or not flight or not session.client or not session.video:
            return data
        state = session.client.state
        _, _, video_age = session.video.latest()
        data |= {
            "mode": flight.mode,
            "flight_seconds": round(flight.flight_seconds, 1),
            "sticks": astuple(flight.sticks),
            "fresh": session.client.state_is_fresh,
            "link": session.link.mode if session.link else "simulator",
            "network": session.link.ssid if session.link else "Simulated drone",
            "signal": self._wifi_signal(),
            "frames": session.video.frames,
            "video_live": video_age < 1.0,
        }
        if flight.guard:
            eyes = self.eyes
            data["guard"] = {
                "on": flight.guard.enabled,
                "action": flight.guard_action,
                "ahead": flight.guard.distance,
                "rate": round(eyes.rate, 1) if eyes else 0,
            }
        if state:
            data["state"] = {
                "battery": state.bat,
                "height": state.h,
                "pitch": state.pitch,
                "roll": state.roll,
                "yaw": state.yaw,
                # The drone reports tenths of a metre per second.
                "speed": round(math.hypot(state.vgx, state.vgy, state.vgz) / 10, 1),
                "temperature": state.temph,
            }
        return data

    def next_jpeg(self, after: int, timeout: float = 0.5, depth: bool = False) -> tuple[int, bytes]:
        """The newest frame later than `after`, or empty bytes if none came in time."""
        session = self.session
        video = session.video if session else None
        if not video:
            time.sleep(timeout)
            return 0, b""
        if after > video.frames:
            after = 0  # reconnected: frame numbers started again
        number, image, _ = video.wait_newer(after, timeout)
        if image is None or number == after:
            return after, b""
        reading = self.eyes.reading if depth and self.eyes else None
        if reading and reading.map is not None:
            ok, data = cv2.imencode(".jpg", paint(image, reading.map), [cv2.IMWRITE_JPEG_QUALITY, 80])
            return number, data.tobytes() if ok else b""
        with self._jpeg_lock:
            if self._jpeg[0] != number:
                ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
                self._jpeg = (number, data.tobytes() if ok else b"")
            return self._jpeg
