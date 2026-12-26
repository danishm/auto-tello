"""Thin ctypes wrapper over the Windows Native Wifi API (wlanapi.dll).

Only what the Tello link needs: list adapters, scan, connect, disconnect, and
look up the IPv4 address of an adapter.

Dual-STA cards also have a second station interface. It is no use here: Windows
mirrors the main network onto it and rejects WlanConnect and WlanDisconnect
there with error 1168 (tried on a FastConnect 7800, December 2026).
"""

from __future__ import annotations

import ctypes as C
import threading
import time
import uuid
from ctypes import wintypes as W
from dataclasses import dataclass
from xml.sax.saxutils import escape

ERROR_SUCCESS = 0
ERROR_ACCESS_DENIED = 5

OP_INTERFACE_STATE = 6
OP_CURRENT_CONNECTION = 7

STATE_NAMES = {
    0: "not_ready",
    1: "connected",
    2: "ad_hoc",
    3: "disconnecting",
    4: "disconnected",
    5: "associating",
    6: "discovering",
    7: "authenticating",
}

MODE_PROFILE = 0
BSS_INFRASTRUCTURE = 1
PROFILE_USER = 2

NOTIFY_ACM = 0x8
ACM_CONNECTION_COMPLETE = 10
ACM_CONNECTION_ATTEMPT_FAIL = 11


class GUID(C.Structure):
    _fields_ = [("raw", C.c_ubyte * 16)]
    _align_ = 4

    @classmethod
    def of(cls, text: str) -> GUID:
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)

    def __str__(self) -> str:
        return str(uuid.UUID(bytes_le=bytes(self.raw)))


class _InterfaceInfo(C.Structure):
    _fields_ = [("guid", GUID), ("description", C.c_wchar * 256), ("state", W.DWORD)]


class _InterfaceList(C.Structure):
    _fields_ = [("count", W.DWORD), ("index", W.DWORD), ("items", _InterfaceInfo * 1)]


class _Ssid(C.Structure):
    _fields_ = [("length", W.ULONG), ("data", C.c_ubyte * 32)]

    def text(self) -> str:
        return bytes(self.data[: min(self.length, 32)]).decode("utf-8", "replace")


class _Association(C.Structure):
    _fields_ = [
        ("ssid", _Ssid),
        ("bss_type", W.DWORD),
        ("bssid", C.c_ubyte * 6),
        ("phy_type", W.DWORD),
        ("phy_index", W.ULONG),
        ("signal", W.ULONG),
        ("rx", W.ULONG),
        ("tx", W.ULONG),
    ]


class _ConnectionAttributes(C.Structure):
    _fields_ = [
        ("state", W.DWORD),
        ("mode", W.DWORD),
        ("profile", C.c_wchar * 256),
        ("association", _Association),
        ("security_enabled", W.BOOL),
        ("onex_enabled", W.BOOL),
        ("auth", W.DWORD),
        ("cipher", W.DWORD),
    ]


class _AvailableNetwork(C.Structure):
    _fields_ = [
        ("profile", C.c_wchar * 256),
        ("ssid", _Ssid),
        ("bss_type", W.DWORD),
        ("bssid_count", W.ULONG),
        ("connectable", W.BOOL),
        ("not_connectable_reason", W.DWORD),
        ("phy_count", W.ULONG),
        ("phy_types", W.DWORD * 8),
        ("more_phy", W.BOOL),
        ("signal", W.ULONG),
        ("secured", W.BOOL),
        ("auth", W.DWORD),
        ("cipher", W.DWORD),
        ("flags", W.DWORD),
        ("reserved", W.DWORD),
    ]


class _AvailableNetworkList(C.Structure):
    _fields_ = [("count", W.DWORD), ("index", W.DWORD), ("items", _AvailableNetwork * 1)]


class _ConnectionParameters(C.Structure):
    _fields_ = [
        ("mode", W.DWORD),
        ("profile", W.LPCWSTR),
        ("ssid", C.POINTER(_Ssid)),
        ("bssids", C.c_void_p),
        ("bss_type", W.DWORD),
        ("flags", W.DWORD),
    ]


class _NotificationData(C.Structure):
    _fields_ = [
        ("source", W.DWORD),
        ("code", W.DWORD),
        ("guid", GUID),
        ("size", W.DWORD),
        ("data", C.c_void_p),
    ]


class _ConnectionNotification(C.Structure):
    _fields_ = [
        ("mode", W.DWORD),
        ("profile", C.c_wchar * 256),
        ("ssid", _Ssid),
        ("bss_type", W.DWORD),
        ("secured", W.BOOL),
        ("reason", W.DWORD),
        ("flags", W.DWORD),
    ]


_Callback = C.WINFUNCTYPE(None, C.POINTER(_NotificationData), C.c_void_p)


class _SocketAddress(C.Structure):
    _fields_ = [("sockaddr", C.c_void_p), ("length", C.c_int)]


class _Unicast(C.Structure):
    pass


_Unicast._fields_ = [
    ("length", W.ULONG),
    ("flags", W.DWORD),
    ("next", C.POINTER(_Unicast)),
    ("address", _SocketAddress),
]


class _Adapter(C.Structure):
    pass


_Adapter._fields_ = [
    ("length", W.ULONG),
    ("if_index", W.DWORD),
    ("next", C.POINTER(_Adapter)),
    ("name", C.c_char_p),
    ("unicast", C.POINTER(_Unicast)),
]


class WlanError(OSError):
    def __init__(self, call: str, code: int):
        self.call, self.code = call, code
        hint = ""
        if code == ERROR_ACCESS_DENIED:
            hint = (
                " Windows blocks Wi-Fi scanning unless location access is on: "
                "Settings > Privacy & security > Location > 'Let desktop apps access your location'."
            )
        shown = str(code) if code < 0x10000 else f"0x{code:08x}"  # driver errors are 32-bit
        text = C.FormatError(C.c_int32(code).value).strip()
        super().__init__(f"{call} failed ({shown}): {text}{hint}")


@dataclass(frozen=True)
class Interface:
    guid: str
    description: str
    state: str


@dataclass(frozen=True)
class Connection:
    state: str
    profile: str
    ssid: str
    signal: int


@dataclass(frozen=True)
class Network:
    ssid: str
    signal: int
    secured: bool


def ipv4_of(guid: str) -> list[str]:
    """IPv4 addresses currently assigned to the interface with this GUID."""
    fn = C.WinDLL("iphlpapi").GetAdaptersAddresses
    fn.argtypes = [W.ULONG, W.ULONG, C.c_void_p, C.c_void_p, C.POINTER(W.ULONG)]
    fn.restype = W.ULONG
    size = W.ULONG(32768)
    for _ in range(4):
        buf = C.create_string_buffer(size.value)
        code = fn(2, 0x2 | 0x4 | 0x8, None, buf, C.byref(size))  # AF_INET, skip any/multi/dns
        if code != 111:  # ERROR_BUFFER_OVERFLOW
            break
    if code != ERROR_SUCCESS:
        return []
    wanted = "{" + guid.lower() + "}"
    node = C.cast(buf, C.POINTER(_Adapter))
    while node:
        adapter = node.contents
        if adapter.name.decode("ascii", "replace").lower() == wanted:
            found, uni = [], adapter.unicast
            while uni:
                raw = C.string_at(uni.contents.address.sockaddr, 8)
                found.append(".".join(str(b) for b in raw[4:8]))
                uni = uni.contents.next
            return found
        node = adapter.next
    return []


def profile_xml(ssid: str, password: str | None = None) -> str:
    """A manual-connect profile, so Windows never joins the drone by itself."""
    if password:
        auth, cipher = "WPA2PSK", "AES"
        key = (
            "<sharedKey><keyType>passPhrase</keyType><protected>false</protected>"
            f"<keyMaterial>{escape(password)}</keyMaterial></sharedKey>"
        )
    else:
        auth, cipher, key = "open", "none", ""
    name = escape(ssid)
    return (
        '<?xml version="1.0"?>'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">'
        f"<name>{name}</name><SSIDConfig><SSID><hex>{ssid.encode().hex().upper()}</hex>"
        f"<name>{name}</name></SSID></SSIDConfig>"
        "<connectionType>ESS</connectionType><connectionMode>manual</connectionMode>"
        f"<MSM><security><authEncryption><authentication>{auth}</authentication>"
        f"<encryption>{cipher}</encryption><useOneX>false</useOneX></authEncryption>"
        f"{key}</security></MSM></WLANProfile>"
    )


class Wlan:
    """An open handle to the WLAN service."""

    def __init__(self) -> None:
        self._dll = C.WinDLL("wlanapi")
        self._declare()
        self._handle = W.HANDLE()
        version = W.DWORD()
        self._check(
            "WlanOpenHandle",
            self._dll.WlanOpenHandle(2, None, C.byref(version), C.byref(self._handle)),
        )
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._callback = _Callback(self._on_notification)  # keep a reference: the DLL calls it
        self._dll.WlanRegisterNotification(
            self._handle, NOTIFY_ACM, False, self._callback, None, None, None
        )

    def _declare(self) -> None:
        g, h, p = C.POINTER(GUID), W.HANDLE, C.c_void_p
        signatures = {
            "WlanOpenHandle": [W.DWORD, p, C.POINTER(W.DWORD), C.POINTER(h)],
            "WlanCloseHandle": [h, p],
            "WlanEnumInterfaces": [h, p, C.POINTER(p)],
            "WlanQueryInterface": [h, g, W.DWORD, p, C.POINTER(W.DWORD), C.POINTER(p), p],
            "WlanScan": [h, g, C.POINTER(_Ssid), p, p],
            "WlanGetAvailableNetworkList": [h, g, W.DWORD, p, C.POINTER(p)],
            "WlanSetProfile": [
                h, g, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.BOOL, p, C.POINTER(W.DWORD),
            ],
            "WlanConnect": [h, g, C.POINTER(_ConnectionParameters), p],
            "WlanDisconnect": [h, g, p],
            "WlanRegisterNotification": [h, W.DWORD, W.BOOL, _Callback, p, p, p],
            "WlanReasonCodeToString": [W.DWORD, W.DWORD, W.LPWSTR, p],
        }
        for name, args in signatures.items():
            fn = getattr(self._dll, name)
            fn.argtypes, fn.restype = args, W.DWORD
        self._dll.WlanFreeMemory.argtypes = [p]
        self._dll.WlanFreeMemory.restype = None

    @staticmethod
    def _check(call: str, code: int) -> None:
        if code != ERROR_SUCCESS:
            raise WlanError(call, code)

    def _on_notification(self, data, _context) -> None:
        try:
            note = data.contents
            if note.code not in (ACM_CONNECTION_COMPLETE, ACM_CONNECTION_ATTEMPT_FAIL):
                return
            if not note.data or note.size < C.sizeof(_ConnectionNotification):
                return
            info = C.cast(note.data, C.POINTER(_ConnectionNotification)).contents
            if info.reason:
                with self._lock:
                    self._failures[str(note.guid)] = info.reason
        except Exception:  # never let an exception cross into the DLL
            pass

    def close(self) -> None:
        if self._handle:
            self._dll.WlanCloseHandle(self._handle, None)
            self._handle = W.HANDLE()

    def __enter__(self) -> Wlan:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- interfaces -------------------------------------------------------

    def _read_interfaces(self, pointer) -> list[Interface]:
        head = C.cast(pointer, C.POINTER(_InterfaceList)).contents
        base = pointer.value + _InterfaceList.items.offset
        array = (_InterfaceInfo * head.count).from_address(base)
        return [
            Interface(str(i.guid), i.description, STATE_NAMES.get(i.state, str(i.state)))
            for i in array
        ]

    def interfaces(self) -> list[Interface]:
        """One interface per physical adapter."""
        pointer = C.c_void_p()
        self._check(
            "WlanEnumInterfaces",
            self._dll.WlanEnumInterfaces(self._handle, None, C.byref(pointer)),
        )
        try:
            return self._read_interfaces(pointer)
        finally:
            self._dll.WlanFreeMemory(pointer)

    def _query(self, guid: str, opcode: int):
        size, pointer = W.DWORD(), C.c_void_p()
        code = self._dll.WlanQueryInterface(
            self._handle, C.byref(GUID.of(guid)), opcode, None, C.byref(size), C.byref(pointer), None
        )
        return code, pointer

    def connection(self, guid: str) -> Connection | None:
        """The current connection, or None when the interface isn't connected."""
        code, pointer = self._query(guid, OP_CURRENT_CONNECTION)
        if code != ERROR_SUCCESS or not pointer:
            return None
        try:
            a = C.cast(pointer, C.POINTER(_ConnectionAttributes)).contents
            return Connection(
                STATE_NAMES.get(a.state, str(a.state)),
                a.profile,
                a.association.ssid.text(),
                int(a.association.signal),
            )
        finally:
            self._dll.WlanFreeMemory(pointer)

    # -- networks ---------------------------------------------------------

    def scan(self, guid: str, ssid: str | None = None) -> None:
        target = None
        if ssid:
            raw = ssid.encode()[:32]
            target = C.byref(_Ssid(len(raw), (C.c_ubyte * 32)(*raw)))
        self._check(
            "WlanScan", self._dll.WlanScan(self._handle, C.byref(GUID.of(guid)), target, None, None)
        )

    def networks(self, guid: str) -> list[Network]:
        pointer = C.c_void_p()
        self._check(
            "WlanGetAvailableNetworkList",
            self._dll.WlanGetAvailableNetworkList(
                self._handle, C.byref(GUID.of(guid)), 0, None, C.byref(pointer)
            ),
        )
        try:
            head = C.cast(pointer, C.POINTER(_AvailableNetworkList)).contents
            base = pointer.value + _AvailableNetworkList.items.offset
            best: dict[str, Network] = {}
            for n in (_AvailableNetwork * head.count).from_address(base):
                net = Network(n.ssid.text(), int(n.signal), bool(n.secured))
                if net.ssid and (net.ssid not in best or best[net.ssid].signal < net.signal):
                    best[net.ssid] = net
            return sorted(best.values(), key=lambda n: -n.signal)
        finally:
            self._dll.WlanFreeMemory(pointer)

    # -- connect ----------------------------------------------------------

    def set_profile(self, guid: str, xml: str) -> None:
        """Save a profile for the current Windows user only."""
        reason = W.DWORD()
        code = self._dll.WlanSetProfile(
            self._handle, C.byref(GUID.of(guid)), PROFILE_USER, xml, None, True, None, C.byref(reason)
        )
        self._check("WlanSetProfile", code)

    def connect_profile(self, guid: str, name: str) -> None:
        """Start connecting with a saved profile. Returns before it completes."""
        with self._lock:
            self._failures.pop(guid, None)
        params = _ConnectionParameters(MODE_PROFILE, name, None, None, BSS_INFRASTRUCTURE, 0)
        self._check(
            "WlanConnect",
            self._dll.WlanConnect(self._handle, C.byref(GUID.of(guid)), C.byref(params), None),
        )

    def disconnect(self, guid: str) -> None:
        self._check(
            "WlanDisconnect", self._dll.WlanDisconnect(self._handle, C.byref(GUID.of(guid)), None)
        )

    def failure_reason(self, guid: str) -> str | None:
        """Why the last connection attempt on this interface failed, if it did."""
        with self._lock:
            code = self._failures.get(guid)
        if not code:
            return None
        text = C.create_unicode_buffer(512)
        self._dll.WlanReasonCodeToString(code, 512, text, None)
        return f"{text.value.strip() or 'unknown reason'} (0x{code:x})"

    def wait_connected(self, guid: str, ssid: str, timeout: float) -> bool:
        """Wait until the interface is on `ssid`; stops early on a reported failure."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = self.connection(guid)
            if current and current.state == "connected" and current.ssid == ssid:
                return True
            if self.failure_reason(guid):
                return False
            time.sleep(0.2)
        return False
