"""One connection to the drone: Wi-Fi link + client + video + crash protection."""

from __future__ import annotations

from collections.abc import Callable

from . import guardian
from .config import Config
from .drone.client import CommandError, TelloClient
from .drone.video import VideoReceiver
from .events import EventLog
from .lock import Lock
from .net.link import Link, LinkManager, Memory


class Session:
    def __init__(
        self,
        config: Config,
        log: EventLog | None = None,
        say: Callable[[str], None] = print,
        use_wifi: bool = True,
        guard: bool = True,
        sdk: bool = True,  # False: join the network only, for the binary protocol
    ):
        self.config, self.log, self.say = config, log or EventLog(), say
        self.use_wifi, self.guard, self.sdk = use_wifi, guard, sdk
        self.local_ip = ""
        self.memory = Memory(config.state_dir)
        self.lock = Lock(config.state_dir)
        self.links: LinkManager | None = None
        self.link: Link | None = None
        self.client: TelloClient | None = None
        self.video: VideoReceiver | None = None

    def open(self) -> Session:
        c = self.config
        if not self.lock.acquire(0.5):
            self.say("Waiting for another AutoTello, or the clean-up after a crash, to finish")
            if not self.lock.acquire(75.0):
                raise RuntimeError("Another AutoTello is still using the drone. Close it first.")
        try:
            if self.guard:
                guardian.start()  # first: from here on, a crash gets cleaned up
            guardian.clean_up(self.memory)  # lands the drone before the Wi-Fi moves
            if self.use_wifi:
                self.links = LinkManager(c, say=self.say)
                self.link = self.links.connect()
                self.say(f"On {self.link.ssid} via {self.link.mode}")
            self.local_ip = local_ip = c.local_ip or (self.link.local_ip if self.link else "")
            self.memory.write(
                "session",
                {
                    "local_ip": local_ip,
                    "drone_ip": c.drone_ip,
                    "command_port": c.command_port,
                    "local_command_port": c.local_command_port,
                },
            )
            if not self.sdk:
                return self
            self.client = TelloClient(
                local_ip, c.drone_ip, c.command_port, c.local_command_port, c.state_port, self.log
            )
            self.client.enter_sdk_mode()
            self.video = VideoReceiver(local_ip, c.drone_ip, c.video_port)
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> bool:
        """Leave cleanly. False if home Wi-Fi could not be restored yet."""
        if self.video and self.client:  # so the next session starts on a fresh keyframe
            try:
                self.client.ask("streamoff", timeout=1.0)
            except CommandError:
                pass
        for part in (self.video, self.client):
            if part:
                part.close()
        self.video = self.client = None
        self.memory.clear("session")
        links, self.links = self.links, None
        try:
            return links.close() if links else True
        finally:
            self.lock.release()

    def __enter__(self) -> Session:
        return self.open()

    def __exit__(self, *_exc) -> None:
        self.close()
