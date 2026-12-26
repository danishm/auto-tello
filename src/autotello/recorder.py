"""Saves each flight, take-off to landing, under flights/<time>/."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from collections.abc import Callable

from .drone.client import TelloClient
from .drone.video import VideoReceiver
from .events import EventLog


class FlightRecorder:
    """log.jsonl holds events plus ten telemetry lines a second; video.h264 is the raw stream."""

    def __init__(self, root: Path, log: EventLog, client: TelloClient, video: VideoReceiver):
        self._root, self._log, self._client, self._video = root, log, client, video
        self._lock = threading.Lock()
        self._file = None
        self._stop = threading.Event()
        self._unsubscribe: Callable[[], None] = log.subscribe(self._on_event)

    def _on_event(self, event: dict) -> None:
        if event["kind"] == "mode" and event["mode"] != "ground" and not self._file:
            self._start()
        self._write(event)
        if event["kind"] == "mode" and event["mode"] == "ground" and self._file:
            self._finish()

    def _write(self, line: dict) -> None:
        with self._lock:
            if self._file:
                self._file.write(json.dumps(line) + "\n")

    def _start(self) -> None:
        folder = self._root / time.strftime("%Y%m%d-%H%M%S")
        folder.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._file = (folder / "log.jsonl").open("a", encoding="utf-8")
        self._video.start_recording(folder / "video.h264")
        self._stop = threading.Event()
        threading.Thread(target=self._telemetry, args=(self._stop,), daemon=True).start()

    def _telemetry(self, stop: threading.Event) -> None:
        while not stop.wait(0.1):
            if self._client.state and self._client.state_is_fresh:
                self._write({"t": time.time(), "kind": "state", **vars(self._client.state)})

    def _finish(self) -> None:
        self._stop.set()
        self._video.stop_recording()
        with self._lock:
            if self._file:
                self._file.close()
                self._file = None

    def close(self) -> None:
        self._unsubscribe()
        self._finish()
