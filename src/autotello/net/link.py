"""Joins the Tello's Wi-Fi and puts everything back afterwards.

Two ways, tried in this order:
  dedicated  a second physical adapter (USB dongle); home Wi-Fi untouched
  switch     moves the main Wi-Fi to the Tello and restores it afterwards
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

from ..config import Config
from . import wlan as wlan_api
from .wlan import Interface, Wlan, WlanError, profile_xml

TELLO_PREFIX = "TELLO-"
TELLO_NET = "192.168.10."
DRONE_HINT = (
    "Is it on? Give it a few seconds after its light has cycled through the colours. "
    "Left waiting, it gets hot and switches itself off."
)


class LinkError(RuntimeError):
    pass


@dataclass(frozen=True)
class Link:
    mode: str
    guid: str
    ssid: str
    local_ip: str


class Memory:
    """Small JSON files that survive a crash."""

    def __init__(self, folder: Path):
        self.folder = folder

    def read(self, name: str) -> dict:
        try:
            return json.loads((self.folder / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write(self, name: str, data: dict) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self.folder / f"{name}.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(target)

    def clear(self, name: str) -> None:
        (self.folder / f"{name}.json").unlink(missing_ok=True)


def restore_home(wlan: Wlan, memory: Memory, timeout: float = 25.0) -> bool:
    """Reconnect the network recorded before an auto-switch. True if nothing is left to do."""
    saved = memory.read("restore")
    if not saved:
        return True
    guid, profile, ssid = saved["guid"], saved["profile"], saved["ssid"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            wlan.connect_profile(guid, profile)
        except WlanError:
            time.sleep(1.0)
            continue
        if wlan.wait_connected(guid, ssid, min(10.0, max(0.5, deadline - time.monotonic()))):
            memory.clear("restore")
            return True
        time.sleep(0.5)
    return False


class LinkManager:
    def __init__(
        self,
        config: Config,
        wlan: Wlan | None = None,
        ipv4_of: Callable[[str], list[str]] = wlan_api.ipv4_of,
        say: Callable[[str], None] = lambda text: None,
        scan_time: float = 4.0,
        ip_timeout: float = 15.0,
    ):
        self.config = config
        self.memory = Memory(config.state_dir)
        self.wlan = wlan or Wlan()
        self.link: Link | None = None
        self._ipv4_of = ipv4_of
        self._say = say
        self._scan_time = scan_time
        self._ip_timeout = ip_timeout

    # -- choosing ---------------------------------------------------------

    def find_tello(self, interfaces: list[Interface], attempts: int = 3) -> str:
        """The name of the drone's network: configured, remembered, or the only one around."""
        wanted = self.config.ssid or self.memory.read("drone").get("ssid", "")
        seen: set[str] = set()
        for _ in range(attempts):
            for interface in interfaces:
                try:
                    self.wlan.scan(interface.guid)
                except WlanError as error:
                    if error.code == wlan_api.ERROR_ACCESS_DENIED:
                        raise LinkError(str(error)) from error
            time.sleep(self._scan_time)
            for interface in interfaces:
                try:
                    seen |= {n.ssid for n in self.wlan.networks(interface.guid)}
                except WlanError as error:
                    if error.code == wlan_api.ERROR_ACCESS_DENIED:
                        raise LinkError(str(error)) from error
            if wanted in seen:
                return wanted
            tellos = sorted(s for s in seen if s.upper().startswith(TELLO_PREFIX))
            if not wanted and len(tellos) == 1:
                return tellos[0]
            if not wanted and len(tellos) > 1:
                raise LinkError(
                    f"Several Tellos in range: {', '.join(tellos)}. "
                    "Set `ssid` in autotello.toml to yours."
                )
        if wanted:
            raise LinkError(f"{wanted} not found. {DRONE_HINT}")
        raise LinkError(f"No TELLO-* network found. {DRONE_HINT}")

    def options(self, primaries: list[Interface]) -> list[tuple[str, Interface]]:
        """(mode, interface) pairs to try, best first."""
        connected = [p for p in primaries if self.wlan.connection(p.guid)]
        main = connected[0] if connected else primaries[0]
        found: list[tuple[str, Interface]] = [("dedicated", p) for p in primaries if p != main]
        found.append(("switch", main))
        if self.config.link_mode != "auto":
            found = [o for o in found if o[0] == self.config.link_mode]
        return found

    # -- connecting -------------------------------------------------------

    def connect(self) -> Link:
        if self.link:
            return self.link
        if not restore_home(self.wlan, self.memory):
            self._say("Could not restore the Wi-Fi network from the last session.")
        primaries = self.wlan.interfaces()
        if not primaries:
            raise LinkError("No Wi-Fi adapter found, or Wi-Fi is off.")
        ssid = self.find_tello(primaries)
        problems = []
        for mode, interface in self.options(primaries):
            self._say(f"Joining {ssid} ({mode})")
            try:
                self.link = self._join(mode, interface, ssid)
            except (LinkError, WlanError) as error:
                problems.append(f"{mode}: {error}")
                self._say(problems[-1])
                self._undo(mode, interface.guid)
                continue
            self.memory.write("drone", {"ssid": ssid})
            return self.link
        raise LinkError("Could not join the Tello. " + " | ".join(problems or ["no usable adapter"]))

    def _join(self, mode: str, interface: Interface, ssid: str) -> Link:
        guid = interface.guid
        if mode == "switch":
            current = self.wlan.connection(guid)
            if current and current.profile and current.ssid != ssid:
                # Written before we touch anything, so a crash can still be undone.
                self.memory.write(
                    "restore", {"guid": guid, "profile": current.profile, "ssid": current.ssid}
                )
        self.wlan.set_profile(guid, profile_xml(ssid, self.config.wifi_password or None))
        self.wlan.connect_profile(guid, ssid)
        if not self.wlan.wait_connected(guid, ssid, 15.0):
            reason = self.wlan.failure_reason(guid) or "timed out"
            raise LinkError(f"could not connect to {ssid}: {reason}")
        address = self._wait_for_address(guid)
        if not address:
            raise LinkError("connected, but the drone gave no 192.168.10.x address")
        return Link(mode, guid, ssid, address)

    def _wait_for_address(self, guid: str) -> str | None:
        deadline = time.monotonic() + self._ip_timeout
        while time.monotonic() < deadline:
            for address in self._ipv4_of(guid):
                if address.startswith(TELLO_NET):
                    return address
            time.sleep(0.25)
        return None

    # -- leaving ----------------------------------------------------------

    def _undo(self, mode: str, guid: str) -> bool:
        if mode == "switch":
            return restore_home(self.wlan, self.memory)
        try:
            self.wlan.disconnect(guid)
        except WlanError:
            pass  # it never got connected
        return True

    def disconnect(self) -> bool:
        """Leave the Tello. False if the home network could not be restored."""
        if not self.link:
            return restore_home(self.wlan, self.memory)
        link, self.link = self.link, None
        self._say("Leaving the Tello network")
        return self._undo(link.mode, link.guid)

    def close(self) -> bool:
        restored = self.disconnect()
        self.wlan.close()
        return restored
