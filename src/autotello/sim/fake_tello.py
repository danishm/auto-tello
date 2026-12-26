"""A stand-in Tello: same UDP protocol, simple physics, and a rendered box room.

Runs on 127.0.0.2 by default, so the real port numbers work unchanged:
    python -m autotello.sim.fake_tello
"""

from __future__ import annotations

import math
import re
import socket
import threading
import time
from fractions import Fraction

import av
import cv2
import numpy as np
from av.video.frame import PictureType

from ..drone import binary
from ..perception.distance import FOCAL_PX, TILT_DEG

ROOM = np.array([6.0, 5.0, 2.5])  # metres: x, y, z
TAKEOFF_HEIGHT = 0.8
MAX_SPEED = 1.0  # m/s at full stick
MAX_YAW_RATE = 100.0  # degrees/s at full stick
SILENCE_LANDS_AFTER = 15.0
CHUNK = 1460


def render_room(position, yaw_deg: float, size=(240, 180)) -> tuple[np.ndarray, np.ndarray]:
    """What a camera sees inside the box room: (BGR image, depth in metres)."""
    width, height = size
    focal = FOCAL_PX * width / 960
    u, v = np.meshgrid(np.arange(width) - width / 2 + 0.5, np.arange(height) - height / 2 + 0.5)
    yaw = math.radians(yaw_deg)  # positive = clockwise from above
    forward = np.array([math.cos(yaw), -math.sin(yaw), 0.0])
    right = np.array([-math.sin(yaw), -math.cos(yaw), 0.0])
    tilt = math.radians(TILT_DEG)
    level = math.cos(tilt) - v / focal * math.sin(tilt)
    rays = level[..., None] * forward + (u / focal)[..., None] * right
    rays[..., 2] = -(v / focal * math.cos(tilt) + math.sin(tilt))
    rays = np.where(np.abs(rays) < 1e-9, 1e-9, rays)
    position = np.asarray(position, dtype=float)
    distance = (np.where(rays > 0, ROOM, 0.0) - position) / rays
    axis = distance.argmin(axis=2)
    depth = distance.min(axis=2)  # rays are scaled to unit length along the camera axis, so this is depth
    hit = position + rays * depth[..., None]
    positive = np.take_along_axis(rays, axis[..., None], 2)[..., 0] > 0
    face = axis * 2 + positive
    colours = np.array(
        [[90, 130, 200], [200, 140, 90], [110, 180, 110], [170, 110, 170], [80, 100, 120], [215, 215, 215]]
    )
    tiles = (np.floor(hit / 0.5 + 1e-6).astype(int).sum(axis=2) % 2) * 0.25 + 0.75
    fade = np.clip(1.15 - depth / 12, 0.4, 1.0)
    image = colours[face] * (tiles * fade)[..., None]
    return image.astype(np.uint8), depth


class FakeTello:
    def __init__(
        self,
        ip: str = "127.0.0.2",
        command_port: int = 8889,
        client_state_port: int = 8890,
        client_video_port: int = 11111,
        speedup: float = 1.0,
        battery: int = 87,
        video: bool = True,
    ):
        self.speedup, self.battery, self.video = speedup, battery, video
        self.client_state_port, self.client_video_port = client_state_port, client_video_port
        self.position = np.array([1.5, 2.5, 0.0])
        self.yaw = 0.0
        self.velocity = np.zeros(3)
        self.sticks = (0, 0, 0, 0)
        self.mode = "ground"  # ground | taking_off | flying | landing
        self.sdk = False
        self.streaming = False
        self._keyframe_due = False
        self.refuse_takeoff = ""  # tests: answer this and stay down, as with a sensor fault
        self.imu_fault = False
        self.binary_received: list[int] = []
        self._binary_client: tuple[str, int] | None = None
        self._calibration: int | None = None
        self.stray_error = False  # tests: answer "error" but take off anyway
        self.mute = False  # tests: receive commands but never answer
        self.received: list[str] = []
        self.landed_because = ""
        self._client: tuple[str, int] | None = None
        self._takeoff_reply: tuple[str, int] | None = None
        self._land_reply: tuple[str, int] | None = None
        self._last_command = time.monotonic()
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind((ip, command_port))
        self._socket.settimeout(0.1)
        self.address = self._socket.getsockname()
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._out.bind((ip, 0))
        jobs = [self._commands, self._physics, self._telemetry] + ([self._stream] if video else [])
        self._threads = [threading.Thread(target=job, daemon=True) for job in jobs]
        for thread in self._threads:
            thread.start()

    # -- protocol ---------------------------------------------------------

    def _reply(self, text: str, to) -> None:
        if not self.mute:
            self._socket.sendto(text.encode(), to)

    def _commands(self) -> None:
        while not self._closed.is_set():
            try:
                data, sender = self._socket.recvfrom(1024)
            except (TimeoutError, ConnectionResetError):
                continue
            except OSError:
                return
            if data[:1] == b"\xcc" or data.startswith(b"conn_req:"):
                self._binary(data, sender)
                continue
            command = data.decode("ascii", "ignore").strip()
            with self._lock:
                self.received.append(command)
                self._last_command = time.monotonic()
                if command == "command":
                    self.sdk, self._client = True, sender
                    self._reply("ok", sender)
                elif self.sdk:
                    self._handle(command, sender)

    def _binary(self, data: bytes, sender) -> None:
        """Enough of the phone app's protocol for the fault flags and the calibration."""
        if self.sdk:
            return  # like the real one: one protocol per power-up
        if data.startswith(b"conn_req:"):
            self._binary_client = sender
            self._socket.sendto(b"conn_ack:" + data[9:], sender)
            return
        message = binary.decode(data)
        if not message:
            return
        command, _ = message
        self.binary_received.append(command)
        if command == binary.VERSION:
            self._socket.sendto(binary.encode(command, 0xB0, b"\0" + b"01.04.92.01"), sender)
        elif command == binary.CALIBRATION_START:
            self._calibration = 0
        elif command == binary.CALIBRATION_STATUS and self._calibration is not None:
            self._calibration = min(60, self._calibration + 1)
            steps = self._calibration // 10
            if steps == 6:
                self.imu_fault = False
            status = bytes([0, (1 << steps) - 1, 0, 94 + steps, 0])
            self._socket.sendto(binary.encode(command, 0xB0, status), sender)

    def _handle(self, command: str, sender) -> None:
        if match := re.fullmatch(r"rc (-?\d+) (-?\d+) (-?\d+) (-?\d+)", command):
            self.sticks = tuple(max(-100, min(100, int(v))) for v in match.groups())
        elif command == "takeoff":
            if self.mode != "ground" or self.refuse_takeoff or self.imu_fault:
                self._reply(self.refuse_takeoff or "error", sender)
            elif self.battery < 10:
                self._reply("error Low battery", sender)
            else:
                self.mode, self._takeoff_reply, self.sticks = "taking_off", sender, (0, 0, 0, 0)
                if self.stray_error:
                    self._takeoff_reply = None
                    self._reply("error", sender)
        elif command == "land":
            if self.mode == "ground":
                self._reply("error Motor stop", sender)
            else:
                self._land("command")
                self._land_reply = sender
        elif command == "emergency":
            self.mode, self.sticks, self.landed_because = "ground", (0, 0, 0, 0), "emergency"
            self.position[2] = 0.0
            self._reply("ok", sender)
        elif command in ("streamon", "streamoff"):
            self.streaming = self._keyframe_due = command == "streamon"
            self._reply("ok", sender)
        elif command == "battery?":
            self._reply(str(self.battery), sender)
        else:
            self._reply(f"unknown command: {command}", sender)

    def _land(self, reason: str) -> None:
        self.mode, self.sticks, self.landed_because = "landing", (0, 0, 0, 0), reason

    # -- physics ----------------------------------------------------------

    def _physics(self) -> None:
        last = time.monotonic()
        while not self._closed.wait(0.02):
            now = time.monotonic()
            dt, last = (now - last) * self.speedup, now
            with self._lock:
                self._step(dt)
                silent = (now - self._last_command) * self.speedup
                if self.mode in ("flying", "taking_off") and silent > SILENCE_LANDS_AFTER:
                    self._land("silence")

    def _step(self, dt: float) -> None:
        if self.mode == "ground":
            self.velocity[:] = 0
            return
        side, ahead, up, turn = (s / 100 for s in self.sticks)
        if self.mode == "taking_off":
            target = np.array([0, 0, 0.6])
        elif self.mode == "landing":
            target = np.array([0, 0, -0.5])
        else:
            yaw = math.radians(self.yaw)
            target = MAX_SPEED * np.array(
                [
                    ahead * math.cos(yaw) - side * math.sin(yaw),
                    -ahead * math.sin(yaw) - side * math.cos(yaw),
                    up,
                ]
            )
            self.yaw = (self.yaw + turn * MAX_YAW_RATE * dt + 180) % 360 - 180
        self.velocity += (target - self.velocity) * min(1.0, dt / 0.25)
        self.position = np.clip(self.position + self.velocity * dt, 0.0, ROOM - 0.1)
        if self.mode == "taking_off" and self.position[2] >= TAKEOFF_HEIGHT:
            self.mode = "flying"
            if self._takeoff_reply:
                self._reply("ok", self._takeoff_reply)
        elif self.mode == "landing" and self.position[2] <= 0.0:
            self.mode = "ground"
            if self._land_reply:
                self._reply("ok", self._land_reply)
                self._land_reply = None

    # -- telemetry and video ----------------------------------------------

    def _telemetry(self) -> None:
        while not self._closed.wait(0.1):
            if self._binary_client and not self.sdk:
                payload = bytearray(24)
                payload[10], payload[12] = int(self.imu_fault), self.battery
                packet = binary.encode(binary.FLIGHT, 0x88, bytes(payload))
                self._socket.sendto(packet, self._binary_client)
            with self._lock:
                if not self._client:
                    continue
                x, y, z = self.velocity * 10
                height = int(self.position[2] * 100)
                text = (
                    f"pitch:0;roll:0;yaw:{int(self.yaw)};vgx:{int(x)};vgy:{int(y)};vgz:{int(z)};"
                    f"templ:60;temph:63;tof:{max(10, height)};h:{height};bat:{self.battery};"
                    f"baro:{100 + height / 100:.2f};time:0;agx:0.00;agy:0.00;agz:-1000.00;\r\n"
                )
                target = (self._client[0], self.client_state_port)
            self._out.sendto(text.encode(), target)

    def _stream(self) -> None:
        encoder = av.CodecContext.create("libx264", "w")
        encoder.width, encoder.height, encoder.pix_fmt = 960, 720, "yuv420p"
        encoder.time_base, encoder.framerate = Fraction(1, 30), Fraction(30)
        encoder.bit_rate = 4_000_000
        encoder.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "x264-params": "keyint=30:repeat-headers=1",
        }
        count, due = 0, time.monotonic()
        while not self._closed.is_set():
            # Sleep to a schedule: a fixed pause would add the render time to every frame.
            due = max(due + 1 / 30, time.monotonic() - 0.1)
            time.sleep(max(0.0, due - time.monotonic()))
            with self._lock:
                active, client = self.streaming, self._client
                keyframe, self._keyframe_due = self._keyframe_due, False
                position, yaw = self.position.copy(), self.yaw
            if not active or not client:
                continue
            position[2] = max(0.1, position[2])
            image, _ = render_room(position, yaw)
            image = cv2.resize(image, (960, 720), interpolation=cv2.INTER_LINEAR)
            cv2.putText(image, f"SIM {count}", (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3)
            frame = av.VideoFrame.from_ndarray(image, format="bgr24")
            frame.pts, count = count, count + 1
            if keyframe:
                frame.pict_type = PictureType.I
            for packet in encoder.encode(frame):
                data = bytes(packet)
                for start in range(0, len(data), CHUNK):
                    self._out.sendto(data[start : start + CHUNK], (client[0], self.client_video_port))

    def close(self) -> None:
        self._closed.set()
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._socket.close()
        self._out.close()

    def __enter__(self) -> FakeTello:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


if __name__ == "__main__":
    with FakeTello() as drone:
        print(f"Simulated Tello on {drone.address[0]}:{drone.address[1]}. Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
