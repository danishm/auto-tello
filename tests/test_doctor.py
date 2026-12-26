from datetime import datetime

import pytest

from autotello import doctor
from autotello.config import Config
from autotello.drone import binary


def test_encoding_matches_a_known_real_packet():
    # From SMerrony/tello's own tests. A take-off, but never sent anywhere here.
    known = bytes([0xCC, 0x58, 0, 0x7C, 0x68, 0x54, 0, 0, 0, 0xB2, 0x89])
    assert binary.encode(binary.TAKEOFF, 0x68) == known
    assert binary.decode(known) == (binary.TAKEOFF, b"")


def test_damaged_packets_are_ignored():
    good = binary.encode(binary.FLIGHT, 0x88, bytes(24))
    assert binary.decode(good)
    assert binary.decode(good[:-1]) is None and binary.decode(b"") is None
    assert binary.decode(good[:12] + b"\x01" + good[13:]) is None


def test_sticks_are_centred():
    data = binary.centred_sticks(datetime(2026, 12, 25, 17, 30, 5, 999_000))
    packed = int.from_bytes(data[:6], "little")
    assert [(packed >> shift) & 0x7FF for shift in (0, 11, 22, 33)] == [1024] * 4
    assert packed >> 44 == 0 and len(data) == 16


@pytest.fixture
def config(drone, ports, tmp_path, monkeypatch):
    monkeypatch.setattr("autotello.config.ROOT", tmp_path)
    monkeypatch.setattr("autotello.doctor.ROOT", tmp_path)
    monkeypatch.setattr("autotello.guardian.start", lambda: None)
    return Config(
        drone_ip="127.0.0.2", local_ip="127.0.0.1", command_port=drone.address[1],
        local_command_port=ports["command"], state_port=ports["state"], video_port=ports["video"],
    )


SAFE = {binary.VERSION, binary.ACTIVATION, binary.STICKS}


def test_doctor_finds_the_sensor_error_and_only_reads(config, drone, capsys):
    drone.imu_fault = True
    doctor.doctor(config, False, seconds=0.6)
    assert "SENSOR ERROR" in capsys.readouterr().out
    assert set(drone.binary_received) <= SAFE and drone.received == []


def test_doctor_on_a_healthy_drone(config, drone, capsys):
    doctor.doctor(config, False, seconds=0.6)
    assert "no fault" in capsys.readouterr().out


def test_a_flag_that_clears_after_power_up_is_not_a_fault():
    flight = [{"imu": 1}] * 3 + [{"imu": 0}] * 5
    assert "no fault" in doctor.verdict(flight)


def test_calibration_runs_through_and_clears_the_fault(config, drone, capsys):
    drone.imu_fault = True
    assert doctor.calibrate(config, False, ask=lambda _: "yes") == 0
    out = capsys.readouterr().out
    assert "6 of 6" in out and "OFF AND ON" in out and not drone.imu_fault
    assert set(drone.binary_received) <= SAFE | {binary.CALIBRATION_START, binary.CALIBRATION_STATUS}
    assert drone.received == []


@pytest.mark.parametrize("answer, battery", [("no", 87), ("yes", 40)])
def test_calibration_does_not_start_unconfirmed_or_on_low_battery(config, drone, answer, battery):
    drone.battery = battery
    assert doctor.calibrate(config, False, ask=lambda _: answer) == 1
    assert binary.CALIBRATION_START not in drone.binary_received


def test_drone_still_in_text_mode_is_explained(config, drone, capsys, monkeypatch):
    drone.sdk = True
    monkeypatch.setattr(binary.BinaryClient.connect, "__defaults__", (0.3,))
    doctor.doctor(config, False, seconds=0.1)
    assert "off and on" in capsys.readouterr().out
