import pytest

from autotello.config import Config
from autotello.net.link import LinkError, LinkManager, Memory
from autotello.net.wlan import Connection, Interface, Network, WlanError

HOME = Connection("connected", "Home profile", "HomeNet", 90)
MAIN = Interface("main", "Built-in", "connected")
DONGLE = Interface("usb", "USB", "disconnected")


class FakeWlan:
    def __init__(self, primaries=(MAIN,), tellos=("TELLO-ABC123",)):
        self.primaries, self.tellos = list(primaries), tellos
        self.on = {"main": HOME}
        self.refuse = set()  # interfaces that cannot join a Tello
        self.home_failures = 0

    def interfaces(self):
        return self.primaries

    def connection(self, guid):
        return self.on.get(guid)

    def scan(self, guid, ssid=None):
        pass

    def networks(self, guid):
        return [Network("HomeNet", 90, True)] + [Network(t, 70, False) for t in self.tellos]

    def set_profile(self, guid, xml):
        assert "<connectionMode>manual</connectionMode>" in xml

    def connect_profile(self, guid, name):
        if name == "Home profile":
            if self.home_failures:
                self.home_failures -= 1
                raise WlanError("WlanConnect", 31)
            self.on[guid] = HOME
        elif guid in self.refuse:
            raise WlanError("WlanConnect", 1168)
        else:
            self.on[guid] = Connection("connected", name, name, 80)

    def wait_connected(self, guid, ssid, timeout):
        return guid in self.on and self.on[guid].ssid == ssid

    def failure_reason(self, guid):
        return None

    def disconnect(self, guid):
        self.on.pop(guid, None)

    def close(self):
        pass


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr("autotello.config.ROOT", tmp_path)
    monkeypatch.setattr("autotello.net.link.time.sleep", lambda s: None)

    def build(wlan, **settings):
        def address(guid):
            on = wlan.on.get(guid)
            return ["192.168.10.2"] if on and on.ssid.startswith("TELLO") else ["10.0.0.5"]

        return LinkManager(Config(**settings), wlan, address, scan_time=0, ip_timeout=0.05)

    return build


def test_dongle_leaves_home_alone(make):
    wlan = FakeWlan(primaries=(MAIN, DONGLE))
    links = make(wlan)
    link = links.connect()
    assert (link.mode, link.local_ip) == ("dedicated", "192.168.10.2")
    assert wlan.on["main"] == HOME and links.memory.read("restore") == {}
    assert links.disconnect() and "usb" not in wlan.on


@pytest.mark.parametrize("primaries, refuse", [((MAIN,), set()), ((MAIN, DONGLE), {"usb"})])
def test_switches_main_wifi_and_restores_home(make, primaries, refuse):
    wlan = FakeWlan(primaries=primaries)
    wlan.refuse = refuse
    links = make(wlan)
    assert links.connect().mode == "switch"
    assert links.memory.read("restore")["profile"] == "Home profile"
    assert links.disconnect()
    assert wlan.on["main"] == HOME and links.memory.read("restore") == {}


def test_failed_switch_restores_home(make):
    wlan = FakeWlan()
    wlan.refuse = {"main"}
    links = make(wlan, link_mode="switch")
    with pytest.raises(LinkError):
        links.connect()
    assert wlan.on["main"] == HOME and links.memory.read("restore") == {}


def test_restore_retries_and_next_start_finishes_the_job(make):
    wlan = FakeWlan()
    wlan.on = {}
    wlan.home_failures = 2
    links = make(wlan)
    links.memory.write("restore", {"guid": "main", "profile": "Home profile", "ssid": "HomeNet"})
    links.connect()
    # Home came back first; otherwise there would be no home network to record here.
    assert wlan.home_failures == 0
    assert links.memory.read("restore")["profile"] == "Home profile"
    assert links.disconnect()
    assert wlan.on["main"] == HOME and links.memory.read("restore") == {}


def test_remembers_drone_and_ignores_neighbours(make):
    make(FakeWlan()).connect()
    assert make(FakeWlan(tellos=("TELLO-ABC123", "TELLO-OTHER"))).connect().ssid == "TELLO-ABC123"
    with pytest.raises(LinkError, match="TELLO-ABC123 not found"):
        make(FakeWlan(tellos=("TELLO-OTHER",))).connect()


def test_asks_when_several_unknown_tellos(make):
    with pytest.raises(LinkError, match="Several Tellos"):
        make(FakeWlan(tellos=("TELLO-A", "TELLO-B"))).connect()


def test_memory_survives_corrupt_file(tmp_path):
    memory = Memory(tmp_path)
    (tmp_path / "restore.json").write_text("{half")
    assert memory.read("restore") == {}
