"""The Tello's binary protocol, as used by the discontinued phone app.

The text SDK answers a refused take-off with a bare "error". This protocol also carries the
fault flags behind it, and the IMU calibration. It is undocumented by the maker; the layout
follows TelloPy (Apache-2.0, github.com/hanyazou/TelloPy) and SMerrony/tello (MIT).

The drone speaks one protocol per power-up: after the text SDK it must be switched off and on.
"""

from __future__ import annotations

import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from .client import udp_socket

VERSION, ACTIVATION, STICKS, TAKEOFF, FLIGHT = 0x45, 0x47, 0x50, 0x54, 0x56
CALIBRATION_START, CALIBRATION_STATUS = 0x5A, 0x5B
LOG_HEADER, LOG_DATA = 0x1050, 0x1051
QUERY, STICK_TYPE, REPLY = 0x48, 0x60, 0x50


def _crc(data: bytes, value: int, polynomial: int) -> int:
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (polynomial if value & 1 else 0)
    return value


def encode(command: int, packet_type: int, payload: bytes = b"", sequence: int = 0) -> bytes:
    size = 11 + len(payload)
    head = struct.pack("<BH", 0xCC, size << 3)
    head += bytes([_crc(head, 0x77, 0x8C)])
    body = head + struct.pack("<BHH", packet_type, command, sequence) + payload
    return body + struct.pack("<H", _crc(body, 0x3692, 0x8408))


def decode(data: bytes) -> tuple[int, bytes] | None:
    """(command, payload), or None if the packet is damaged or not one of these."""
    if len(data) < 11 or data[0] != 0xCC or struct.unpack_from("<H", data, 1)[0] >> 3 != len(data):
        return None
    if _crc(data[:-2], 0x3692, 0x8408) != struct.unpack_from("<H", data, len(data) - 2)[0]:
        return None
    return struct.unpack_from("<H", data, 5)[0], data[9:-2]


def centred_sticks(now: datetime) -> bytes:
    packed = sum(1024 << shift for shift in (0, 11, 22, 33))
    clock = struct.pack("<4H", now.hour, now.minute, now.second, now.microsecond // 1000 & 0xFF)
    return struct.pack("<Q", packed)[:6] + clock + struct.pack("<H", now.microsecond // 1000 >> 8)


FLAGS = {
    "imu": (10, 0),
    "pressure": (10, 1),
    "down_vision": (10, 2),
    "power": (10, 3),
    "battery": (10, 4),
    "gravity": (10, 5),
    "wind": (10, 7),
    "outage_recording": (17, 4),
    "battery_low": (17, 5),
    "battery_very_low": (17, 6),
    "factory_mode": (17, 7),
    "too_hot": (23, 0),
}


def flight_status(payload: bytes) -> dict | None:
    if len(payload) < 24:
        return None
    status = {name: payload[index] >> bit & 1 for name, (index, bit) in FLAGS.items()}
    return status | {
        "imu_calibration_state": payload[11],
        "battery_percent": payload[12],
        "fly_mode": payload[18],
        "motor_state": payload[21],
    }


@dataclass(frozen=True)
class Calibration:
    steps: int  # orientations accepted, 0..6
    percent: int


class BinaryClient:
    def __init__(self, local_ip: str, drone_ip: str, port: int = 8889, local_port: int = 8889):
        self._address = (drone_ip, port)
        self._socket = udp_socket(local_ip, local_port)
        self._connected, self._closed = threading.Event(), threading.Event()
        self._sequence = 0
        self._lock = threading.Lock()
        self._polling = False
        self.flight: list[dict] = []
        self.replies: dict[int, bytes] = {}  # newest payload per command
        self.other: dict[int, bytes] = {}  # anything we didn't ask for, such as error messages
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def connect(self, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while not self._connected.is_set() and time.monotonic() < deadline:
            self._socket.sendto(b"conn_req:\x96\x17", self._address)
            self._connected.wait(1.0)
        return self._connected.is_set()

    def send(self, command: int, packet_type: int = QUERY, payload: bytes = b"") -> None:
        with self._lock:
            self._sequence = self._sequence + 1 & 0xFFFF
            packet = encode(command, packet_type, payload, self._sequence)
        self._socket.sendto(packet, self._address)

    def query(self, command: int, timeout: float = 2.0) -> bytes | None:
        self.replies.pop(command, None)
        deadline = time.monotonic() + timeout
        while command not in self.replies and time.monotonic() < deadline:
            self.send(command)
            time.sleep(0.25)
        return self.replies.get(command)

    def start_calibration(self) -> None:
        self.replies.pop(CALIBRATION_STATUS, None)
        self.send(CALIBRATION_START)
        self._polling = True

    @property
    def calibration(self) -> Calibration | None:
        data = self.replies.get(CALIBRATION_STATUS)
        return Calibration((data[1] & 0x3F).bit_count(), data[3]) if data and len(data) > 3 else None

    def _run(self) -> None:
        tick = 0.0
        while not self._closed.is_set():
            try:
                if self._connected.is_set() and time.monotonic() - tick > 0.05:
                    tick = time.monotonic()
                    # Centred sticks keep the connection open, as the phone app did.
                    self.send(STICKS, STICK_TYPE, centred_sticks(datetime.now()))
                    if self._polling:
                        self.send(CALIBRATION_STATUS)
                data, sender = self._socket.recvfrom(2048)
            except (TimeoutError, ConnectionResetError):
                continue
            except OSError:
                self._closed.wait(0.05)
                continue
            if sender[0] == self._address[0]:
                self._receive(data)

    def _receive(self, data: bytes) -> None:
        if data.startswith(b"conn_ack:"):
            self._connected.set()
            return
        message = decode(data)
        if not message:
            return
        command, payload = message
        if command == FLIGHT:
            status = flight_status(payload)
            if status:
                self.flight.append(status)
        elif command == LOG_HEADER:
            self.send(LOG_HEADER, REPLY, b"\0" + payload[:2])  # or it repeats this forever
        elif command in (VERSION, ACTIVATION, CALIBRATION_START, CALIBRATION_STATUS):
            self.replies[command] = payload
        elif command != LOG_DATA:
            self.other[command] = payload

    def close(self) -> None:
        self._closed.set()
        self._thread.join(timeout=1.0)
        self._socket.close()

    def __enter__(self) -> BinaryClient:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
