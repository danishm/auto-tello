"""Receives and decodes the Tello's raw H.264 stream (UDP 11111).

Only the newest frame is kept, so a slow consumer skips frames instead of
falling behind the live picture.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import BinaryIO

import av
import numpy as np

from .client import udp_socket


class VideoReceiver:
    def __init__(
        self,
        local_ip: str,
        drone_ip: str = "192.168.10.1",
        port: int = 11111,
    ):
        self.drone_ip = drone_ip
        self.packets = 0
        self.frames = 0
        self.decode_errors = 0
        self.errors_before_first_frame = 0
        self.first_frame_at: float | None = None
        self._new_frame = threading.Condition()
        self._image: np.ndarray | None = None
        self._time = 0.0
        self._closed = threading.Event()
        self._socket = udp_socket(local_ip, port, buffer=2 * 1024 * 1024)
        self._recording: BinaryIO | None = None
        self._recording_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="tello-video", daemon=True)
        self._thread.start()

    @staticmethod
    def _decoder() -> av.CodecContext:
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1  # frame threading would add a frame of delay per thread
        return decoder

    def _run(self) -> None:
        decoder = self._decoder()
        while not self._closed.is_set():
            try:
                data, sender = self._socket.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                if not self._closed.is_set():
                    time.sleep(0.05)
                continue
            if sender[0] != self.drone_ip:
                continue
            self.packets += 1
            with self._recording_lock:
                if self._recording:
                    self._recording.write(data)
            for packet in decoder.parse(data):
                try:
                    decoded = decoder.decode(packet)
                except av.FFmpegError:
                    self.decode_errors += 1  # normal until the first keyframe, or after loss
                    continue
                for frame in decoded:
                    image = frame.to_ndarray(format="bgr24")
                    with self._new_frame:
                        if self.first_frame_at is None:
                            self.first_frame_at = time.monotonic()
                            self.errors_before_first_frame = self.decode_errors
                        self.frames += 1
                        self._image, self._time = image, time.monotonic()
                        self._new_frame.notify_all()

    def latest(self) -> tuple[int, np.ndarray | None, float]:
        """(frame number, BGR image, age in seconds)."""
        with self._new_frame:
            age = time.monotonic() - self._time if self.frames else float("inf")
            return self.frames, self._image, age

    def wait_newer(self, than: int, timeout: float = 1.0) -> tuple[int, np.ndarray | None, float]:
        with self._new_frame:
            self._new_frame.wait_for(lambda: self.frames > than, timeout)
        return self.latest()

    def start_recording(self, path: Path) -> None:
        """Save the raw stream as it arrives; playable from the next keyframe on."""
        self.stop_recording()
        with self._recording_lock:
            self._recording = path.open("wb")

    def stop_recording(self) -> None:
        with self._recording_lock:
            if self._recording:
                self._recording.close()
                self._recording = None

    def close(self) -> None:
        self._closed.set()
        self._thread.join(timeout=1.0)
        self._socket.close()
        self.stop_recording()

    def __enter__(self) -> VideoReceiver:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
