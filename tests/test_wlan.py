from autotello.net.wlan import WlanError


def test_errors_with_driver_codes_are_readable():
    assert "(1168)" in str(WlanError("WlanConnect", 1168))
    assert "0x80342002" in str(WlanError("WlanScan", 0x80342002))
    assert "Location" in str(WlanError("WlanScan", 5))
