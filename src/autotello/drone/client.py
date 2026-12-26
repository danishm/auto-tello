"""UDP client for the Tello text protocol.

Sending never blocks, so `land` and `emergency` can always go out even while an
earlier command is still waiting for its reply. Replies carry no identifier;
each goes to the oldest waiting command it could plausibly answer.
"""

from __future__ import annotations

import itertools
import re
import socket
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field

from ..events import EventLog
from .state import DroneState, parse_state

STATE_FRESH_S = 1.0
_ACK = re.compile(r"^(ok|error.*|out of range.*|false|unknown command.*|unactive.*)$", re.I)
_SLOW = {"takeoff": 20.0, "land": 20.0}


class CommandError(RuntimeError):
    pass


class CommandTimeout(CommandError):
    pass


@dataclass
class _Pending:
    command: str
    source: str
    sent: float
    deadline: float
    future: Future = field(default_factory=Future)
    id: int = field(default_factory=itertools.count(1).__next__)

    def accepts(self, reply: str) -> bool:
        if self.command.endswith("?"):
            return reply.lower() != "ok"
        return bool(_ACK.match(reply))


def udp_socket(ip: str, port: int, buffer: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if buffer:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        sock.settimeout(0.2)
        sock.bind((ip, port))
    except OSError:
        sock.close()
        raise
    return sock


class TelloClient:
    def __init__(
        self,
        local_ip: str,
        drone_ip: str = "192.168.10.1",
        command_port: int = 8889,
        local_command_port: int = 8889,
        state_port: int = 8890,
        log: EventLog | None = None,
    ):
        self.log = log or EventLog()
        self.drone_ip = drone_ip
        self._address = (drone_ip, command_port)
        self._lock = threading.Lock()
        self._pending: deque[_Pending] = deque()
        self._state: DroneState | None = None
        self._state_time = 0.0
        self._closed = threading.Event()
        self._command_socket = udp_socket(local_ip, local_command_port)
        try:
            self._state_socket = udp_socket(local_ip, state_port)
        except OSError:
            self._command_socket.close()
            raise
        self._threads = [
            threading.Thread(target=self._read_replies, name="tello-replies", daemon=True),
            threading.Thread(target=self._read_state, name="tello-state", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    # -- sending ----------------------------------------------------------

    def send(self, command: str, source: str = "system", timeout: float | None = None) -> Future:
        """Send now; the future resolves to the reply text."""
        now = time.monotonic()
        wait = timeout if timeout is not None else _SLOW.get(command, 5.0)
        entry = _Pending(command, source, now, now + wait)
        with self._lock:
            self._pending.append(entry)
        self.log.emit("command", id=entry.id, command=command, source=source)
        try:
            self._command_socket.sendto(command.encode("ascii"), self._address)
        except OSError as error:
            self._finish(entry, error=CommandError(f"could not send '{command}': {error}"))
        return entry.future

    def ask(self, command: str, source: str = "system", timeout: float | None = None) -> str:
        """Send and wait. Raises CommandError if the drone refuses or doesn't answer."""
        return self.send(command, source, timeout).result()

    def rc(self, left_right: int, forward_back: int, up_down: int, yaw: int) -> None:
        """Set stick positions (-100..100). The drone does not acknowledge these."""
        values = (max(-100, min(100, int(v))) for v in (left_right, forward_back, up_down, yaw))
        try:
            self._command_socket.sendto(("rc %d %d %d %d" % tuple(values)).encode(), self._address)
        except OSError as error:
            self.log.emit("warning", text=f"rc not sent: {error}")

    def forget_waiting(self) -> None:
        """Stop waiting for old replies, so that they can't be taken for the answer to a new command."""
        with self._lock:
            waiting = list(self._pending)
            self._pending.clear()
        for entry in waiting:
            self.log.emit("reply", id=entry.id, command=entry.command, source=entry.source,
                          ok=None, reply="no answer", ms=round((time.monotonic() - entry.sent) * 1000))
            entry.future.set_exception(CommandError(f"no answer to '{entry.command}'"))

    def enter_sdk_mode(self, attempts: int = 5) -> None:
        for attempt in range(attempts):
            try:
                self.ask("command", timeout=2.0)
                return
            except CommandTimeout:
                if attempt == attempts - 1:
                    raise

    # -- telemetry --------------------------------------------------------

    @property
    def state(self) -> DroneState | None:
        return self._state

    @property
    def state_age(self) -> float:
        return time.monotonic() - self._state_time if self._state else float("inf")

    @property
    def state_is_fresh(self) -> bool:
        return self.state_age < STATE_FRESH_S

    def wait_for_state(self, timeout: float = 5.0) -> DroneState | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.state_is_fresh:
                return self._state
            time.sleep(0.05)
        return None

    # -- receiving --------------------------------------------------------

    def _finish(self, entry: _Pending, reply: str = "", error: CommandError | None = None) -> None:
        with self._lock:
            if entry not in self._pending:
                return
            self._pending.remove(entry)
        if error is None and _ACK.match(reply) and reply.lower() != "ok":
            error = CommandError(f"drone refused '{entry.command}': {reply}")
        self.log.emit(
            "reply",
            id=entry.id,
            command=entry.command,
            source=entry.source,
            ok=error is None,
            reply=reply or str(error),
            ms=round((time.monotonic() - entry.sent) * 1000),
        )
        if error:
            entry.future.set_exception(error)
        else:
            entry.future.set_result(reply)

    def _expire(self) -> None:
        now = time.monotonic()
        with self._lock:
            late = [p for p in self._pending if p.deadline <= now]
        for entry in late:
            self._finish(entry, error=CommandTimeout(f"no reply to '{entry.command}'"))

    def _receive(self, sock: socket.socket) -> bytes | None:
        try:
            data, sender = sock.recvfrom(2048)
        except (TimeoutError, ConnectionResetError):  # reset: the drone's port isn't open yet
            return None
        except OSError:
            if not self._closed.is_set():
                time.sleep(0.05)  # interface went away; keep trying until closed
            return None
        return data if sender[0] == self.drone_ip else None

    def _read_replies(self) -> None:
        while not self._closed.is_set():
            data = self._receive(self._command_socket)
            self._expire()
            if data is None:
                continue
            reply = data.decode("utf-8", "replace").strip("\x00\r\n ")
            with self._lock:
                match = next((p for p in self._pending if p.accepts(reply)), None)
            if match:
                self._finish(match, reply)
            else:
                self.log.emit("unexpected", text=reply)

    def _read_state(self) -> None:
        while not self._closed.is_set():
            data = self._receive(self._state_socket)
            state = parse_state(data) if data else None
            if state:
                self._state, self._state_time = state, time.monotonic()

    def close(self) -> None:
        self._closed.set()
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._command_socket.close()
        self._state_socket.close()
        with self._lock:
            waiting = list(self._pending)
        for entry in waiting:
            self._finish(entry, error=CommandError("connection closed"))

    def __enter__(self) -> TelloClient:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
