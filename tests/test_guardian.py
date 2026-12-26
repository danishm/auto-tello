"""Kill a real process mid-flight and check that the drone is stopped and landed."""

import os
import subprocess
import sys
import threading
from unittest.mock import MagicMock

from helpers import eventually

from autotello import guardian
from autotello.config import Config
from autotello.lock import Lock
from autotello.net.link import Memory
from autotello.session import Session

PILOT = """
import sys, time
from autotello.config import Config
from autotello.session import Session
c, s, v, d = map(int, sys.argv[1:])
session = Session(Config(drone_ip="127.0.0.2", local_ip="127.0.0.1", command_port=d,
                         local_command_port=c, state_port=s, video_port=v), use_wifi=False).open()
session.client.ask("takeoff")
if "{clean}" == "yes":
    session.client.ask("land"); session.close(); sys.exit()
while True:
    session.client.rc(0, 40, 0, 0)
    print("flying", flush=True)
    time.sleep(0.05)
"""


def fly(ports, drone, home, clean="no"):
    arguments = [ports["command"], ports["state"], ports["video"], drone.address[1]]
    return subprocess.Popen(
        [sys.executable, "-c", PILOT.replace("{clean}", clean), *map(str, arguments)],
        env={**os.environ, "AUTOTELLO_HOME": str(home)},
        stdout=subprocess.PIPE,
        text=True,
    )


def kill(pilot):
    # The venv's python.exe is a stub: kill the whole tree, as closing the app would.
    assert pilot.stdout.readline().strip() == "flying"
    child = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pilot.pid} and Name=\"python.exe\"').ProcessId"],
        capture_output=True, text=True,
    ).stdout.split()
    for pid in [*child[:1], str(pilot.pid)]:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)


def test_killed_mid_flight_stops_then_lands(ports, drone, tmp_path):
    drone.speedup = 2.0  # so the drone's own 15 s silence rule can't be what lands it
    pilot = fly(ports, drone, tmp_path)
    with pilot:
        kill(pilot)
        assert eventually(lambda: drone.landed_because == "command", 8)
        stop = len(drone.received) - 1 - drone.received[::-1].index("rc 0 0 0 0")
        assert "land" in drone.received and "rc 0 40 0 0" not in drone.received[stop:]
        assert eventually(lambda: not (tmp_path / ".state/session.json").exists())


def test_clean_exit_leaves_nothing_for_the_guardian(ports, drone, tmp_path):
    with fly(ports, drone, tmp_path, clean="yes") as pilot:
        pilot.wait(20)
    assert drone.received.count("land") == 1
    assert not (tmp_path / ".state/session.json").exists()


def test_restart_right_after_a_crash_lands_first(ports, drone, tmp_path, monkeypatch):
    """The new session must not touch the Wi-Fi until the drone was told to land."""
    monkeypatch.setattr("autotello.config.ROOT", tmp_path)
    landed_before_restore = []
    monkeypatch.setattr("autotello.net.wlan.Wlan", MagicMock())
    monkeypatch.setattr(
        guardian, "restore_home",
        lambda wlan, memory, timeout: landed_before_restore.append("land" in drone.received),
    )
    drone.speedup = 2.0
    config = Config(
        drone_ip="127.0.0.2", local_ip="127.0.0.1", command_port=drone.address[1],
        local_command_port=ports["command"], state_port=ports["state"], video_port=ports["video"],
    )
    # A crash whose helper never got to run: the restarted program has to do all of it.
    Memory(config.state_dir).write("session", {
        "local_ip": "127.0.0.1", "drone_ip": "127.0.0.2",
        "command_port": drone.address[1], "local_command_port": ports["command"],
    })
    Memory(config.state_dir).write("restore", {"guid": "x", "profile": "Home", "ssid": "Home"})
    with Session(config, use_wifi=False, guard=False):
        assert landed_before_restore == [True]


def test_new_session_waits_for_the_helper(tmp_path, monkeypatch, drone, ports):
    monkeypatch.setattr("autotello.config.ROOT", tmp_path)
    config = Config(
        drone_ip="127.0.0.2", local_ip="127.0.0.1", command_port=drone.address[1],
        local_command_port=ports["command"], state_port=ports["state"], video_port=ports["video"],
    )
    helper = Lock(config.state_dir)
    assert helper.acquire(0)
    said = []
    session = Session(config, use_wifi=False, guard=False, say=said.append)
    thread = threading.Thread(target=session.open)
    thread.start()
    assert eventually(lambda: said) and not drone.received
    helper.release()
    thread.join(5)
    assert session.client and "command" in drone.received
    assert not Lock(config.state_dir).acquire(0)  # the session holds it now
    session.close()
    assert helper.acquire(0)
    helper.release()
