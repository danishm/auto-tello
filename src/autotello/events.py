"""The action log: everything sent to the drone, by whom, and what came back."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from collections.abc import Callable

Listener = Callable[[dict], None]


class EventLog:
    def __init__(self, path: Path | None = None, keep: int = 1000):
        self._lock = threading.Lock()
        self._recent: deque[dict] = deque(maxlen=keep)
        self._listeners: list[Listener] = []
        self._file = None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = path.open("a", encoding="utf-8")

    def emit(self, kind: str, **data) -> dict:
        event = {"t": time.time(), "kind": kind, **data}
        with self._lock:
            self._recent.append(event)
            if self._file:
                self._file.write(json.dumps(event) + "\n")
                self._file.flush()
            listeners = list(self._listeners)
        for listener in listeners:
            listener(event)
        return event

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def recent(self) -> list[dict]:
        with self._lock:
            return list(self._recent)

    def close(self) -> None:
        with self._lock:
            if self._file:
                self._file.close()
                self._file = None
