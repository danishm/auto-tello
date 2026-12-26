"""A detached helper that cleans up if the main program dies.

It waits for the main process to end. If a session file is still there, the
exit was not clean: stop and land the drone first, then restore home Wi-Fi.
It has no console window, so closing the terminal does not kill it.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time

from . import config as config_module
from .drone.client import udp_socket
from .lock import Lock
from .net.link import Memory, restore_home

_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF
_running: subprocess.Popen | None = None


def start() -> None:
    """Launch the guardian for this process, unless it is already running."""
    global _running
    if _running is None or _running.poll() is not None:
        _running = _launch()


def _launch() -> subprocess.Popen:
    arguments = [sys.executable, "-m", "autotello.guardian", str(os.getpid())]
    detached = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    streams = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    try:
        return subprocess.Popen(
            arguments, creationflags=detached | subprocess.CREATE_BREAKAWAY_FROM_JOB, **streams
        )
    except PermissionError:  # the terminal's job object forbids breaking away
        return subprocess.Popen(arguments, creationflags=detached, **streams)


def wait_for_exit(pid: int) -> None:
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(_SYNCHRONIZE, False, pid)
    if handle:
        kernel.WaitForSingleObject(handle, _INFINITE)
        kernel.CloseHandle(handle)


def land_drone(session: dict, repeats: int = 4, interval: float = 0.4) -> None:
    """Best effort: stop, then land. Uses the dead program's port, which the drone knows."""
    address = (session["drone_ip"], session["command_port"])
    for port in (session["local_command_port"], 0):
        try:
            sock = udp_socket(session["local_ip"], port)
            break
        except OSError:
            continue
    else:
        return
    with sock:
        for _ in range(repeats):
            for command in ("command", "rc 0 0 0 0", "land"):
                try:
                    sock.sendto(command.encode(), address)
                except OSError:
                    pass
                time.sleep(0.05)
            time.sleep(interval)


def clean_up(memory: Memory) -> None:
    """Undo an unclean exit. The caller must hold the lock."""
    def note(text: str) -> None:  # the only trace of what happened: there is no console
        memory.folder.mkdir(parents=True, exist_ok=True)
        with (memory.folder / "guardian.log").open("a", encoding="utf-8") as file:
            file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")

    session = memory.read("session")
    if session:
        note("program died while connected: sending stop and land")
        land_drone(session)
        memory.clear("session")
    if memory.read("restore"):
        from .net.wlan import Wlan

        note("restoring home Wi-Fi")
        with Wlan() as wlan:
            restored = restore_home(wlan, memory, timeout=60.0)
        note("home Wi-Fi restored" if restored else "FAILED to restore home Wi-Fi")


def main() -> None:
    wait_for_exit(int(sys.argv[1]))
    folder = config_module.load().state_dir
    # If the program was restarted at once, the new one may hold the lock. It then cleans up
    # itself, and there is nothing left to do here by the time we get in.
    lock = Lock(folder)
    lock.acquire(None)
    try:
        clean_up(Memory(folder))
    finally:
        lock.release()


if __name__ == "__main__":
    main()
