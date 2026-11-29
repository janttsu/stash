"""Which addresses a bookmark fetch may connect to."""

import pytest

from app.net import FetchError, first_public, is_public_address


@pytest.mark.parametrize("addr", [
    "8.8.8.8", "93.184.216.34", "2001:4860:4860::8888", "::ffff:8.8.8.8",
])
def test_public_addresses_are_allowed(addr):
    assert is_public_address(addr)


@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "::1", "::", "fe80::1", "fc00::1", "ff02::1",
    "64:ff9b::169.254.169.254", "64:ff9b::8.8.8.8", "64:ff9b:1::10.0.0.1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:0:a9fe:a9fe",
    "2002:a9fe:a9fe::", "2002:0808:0808::", "2002:7f00:0001::",
    "fe80::1%eth0", "not-an-ip",
])
def test_inside_addresses_are_refused(addr):
    assert not is_public_address(addr)


def test_first_public_skips_inside_addresses():
    assert first_public(["10.0.0.1", "64:ff9b::a9fe:a9fe", "8.8.8.8"]) == "8.8.8.8"
    with pytest.raises(FetchError, match="not allowed"):
        first_public(["127.0.0.1", "64:ff9b::169.254.169.254"])
