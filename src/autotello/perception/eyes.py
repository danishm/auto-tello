"""Runs the depth model beside the flight program, always on the newest picture.

The model lives in its own process: whatever it does, the 20 Hz flight loop keeps its rhythm.
"""

from __future__ import annotations

import multiprocessing
import signal
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from ..drone.client import TelloClient
from ..drone.video import VideoReceiver
from ..events import EventLog
from .distance import SIZE, measure, model_input

ANSWER_TIMEOUT_S = 3.0
START_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Reading:
    ahead: float | None  # metres; None = can't tell
    seen_at: float  # when the picture arrived (monotonic clock)
    floor: float
    map: np.ndarray | None  # distance per pixel, metres


def _worker(pipe, model_path: str) -> None:
    for stop in (signal.SIGINT, signal.SIGBREAK):  # for the main program, which lands first
        signal.signal(stop, signal.SIG_IGN)
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 6
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = onnxruntime.InferenceSession(model_path, options, providers=["CPUExecutionProvider"])
    pipe.send("ready")
    while True:
        try:
            picture, height, pitch = pipe.recv()
            output = session.run(None, {"pixel_values": model_input(picture)})[0][0]
            result, distances = measure(output, height, pitch)
            if distances is not None:
                distances = distances.astype(np.float16)
            pipe.send((result.ahead, result.floor, distances))
        except (EOFError, BrokenPipeError, ConnectionResetError):
            return  # the main program is gone


class Eyes:
    def __init__(self, model: Path, video: VideoReceiver, client: TelloClient, log: EventLog):
        self._model, self._video, self._client, self._log = model, video, client, log
        self.reading: Reading | None = None
        self.rate = 0.0
        self._recent: deque[float] = deque(maxlen=10)
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, name="eyes", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._closed.is_set():
            context = multiprocessing.get_context("spawn")
            ours, theirs = context.Pipe()
            process = context.Process(target=_worker, args=(theirs, str(self._model)), daemon=True)
            try:
                process.start()
                theirs.close()
                self._look(ours)
            except (OSError, EOFError, TimeoutError) as error:
                self.reading = None
                if not self._closed.is_set():
                    self._log.emit("warning", text=f"Obstacle detection restarting: {str(error) or type(error).__name__}")
                    self._closed.wait(1.0)
            finally:
                ours.close()
                process.kill()
                process.join(2.0)

    def _answer(self, pipe, timeout: float):
        deadline = time.monotonic() + timeout
        while not self._closed.is_set():
            if pipe.poll(0.1):
                return pipe.recv()
            if time.monotonic() > deadline:
                raise TimeoutError("no answer from the depth model")
        raise EOFError

    def _look(self, pipe) -> None:
        self._answer(pipe, START_TIMEOUT_S)
        number = 0
        while not self._closed.is_set():
            latest, image, age = self._video.wait_newer(number, 0.5)
            state = self._client.state
            if image is None or latest == number or not state or not self._client.state_is_fresh:
                continue
            number, seen_at = latest, time.monotonic() - age
            picture = cv2.resize(image, SIZE, interpolation=cv2.INTER_AREA)
            pipe.send((picture, state.tof / 100, state.pitch))
            ahead, floor, distances = self._answer(pipe, ANSWER_TIMEOUT_S)
            self.reading = Reading(ahead, seen_at, floor, distances)
            self._recent.append(time.monotonic())
            if len(self._recent) > 1:
                self.rate = (len(self._recent) - 1) / (self._recent[-1] - self._recent[0])

    def close(self) -> None:
        self._closed.set()
        self._thread.join(timeout=5.0)


def paint(image: np.ndarray, distances: np.ndarray) -> np.ndarray:
    """Tint what is near: red within 1 m, amber within 2 m."""
    near = cv2.resize(distances.astype(np.float32), image.shape[1::-1], interpolation=cv2.INTER_LINEAR)
    tint = image.copy()
    tint[near < 2.0] = (20, 160, 250)
    tint[near < 1.0] = (40, 40, 230)
    return cv2.addWeighted(image, 0.6, tint, 0.4, 0)
