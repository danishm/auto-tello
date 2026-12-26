from autotello.drone.state import parse_state

PACKET = (
    b"pitch:-1;roll:2;yaw:-90;vgx:3;vgy:0;vgz:-4;templ:60;temph:63;tof:85;h:80;bat:71;"
    b"baro:101.55;time:12;agx:5.00;agy:-3.00;agz:-999.00;\r\n"
)


def test_parses_all_fields():
    s = parse_state(PACKET)
    assert (s.pitch, s.yaw, s.vgz, s.tof, s.h, s.bat, s.baro) == (-1, -90, -4, 85, 80, 71, 101.55)
    assert s.extra == {}


def test_keeps_unknown_fields():
    s = parse_state(b"mid:-1;mpry:0,0,0;" + PACKET)
    assert s.extra == {"mid": "-1", "mpry": "0,0,0"} and s.bat == 71


def test_rejects_garbage():
    assert parse_state(b"\xff\x00 nonsense") is None
    assert parse_state(b"bat:abc;") is None
    assert parse_state(b"pitch:1;roll:2;") is None
