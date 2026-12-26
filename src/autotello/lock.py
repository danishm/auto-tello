"""One owner of the drone and the Wi-Fi at a time.

Windows releases the lock when its holder dies, however it dies.
"""

from __future__ import annotations

import msvcrt
import time
from pathlib import Path


class Lock:
    def __init__(self, folder: Path):
        self.path = folder / "lock"
        self._file = None

    def acquire(self, timeout: float | None) -> bool:
        """Wait for the lock; `None` waits forever. False if the time ran out."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = self.path.open("a+b")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            file.seek(0)
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                self._file = file
                return True
            except OSError:
                if deadline is not None and time.monotonic() >= deadline:
                    file.close()
                    return False
                time.sleep(0.1)

    def release(self) -> None:
        if self._file:
            self._file.seek(0)
            msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            self._file.close()
            self._file = None
