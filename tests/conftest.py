import socket

import pytest

from autotello.drone.client import TelloClient
from autotello.sim.fake_tello import FakeTello


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


@pytest.fixture
def ports():
    command, state, video = free_ports(3)
    return {"command": command, "state": state, "video": video}


@pytest.fixture
def drone(ports):
    with FakeTello(
        command_port=0,
        client_state_port=ports["state"],
        client_video_port=ports["video"],
        speedup=8.0,
    ) as fake:
        yield fake


@pytest.fixture
def client(drone, ports):
    with TelloClient(
        "127.0.0.1", "127.0.0.2", drone.address[1], ports["command"], ports["state"]
    ) as c:
        yield c
