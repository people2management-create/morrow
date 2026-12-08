from types import SimpleNamespace

import pytest

from app import config
from app.routers import auth as auth_routes


def request_stub(remote_addr="192.0.2.10", forwarded=None):
    headers = {}
    if forwarded is not None:
        headers["x-forwarded-for"] = forwarded
    client = SimpleNamespace(host=remote_addr) if remote_addr is not None else None
    return SimpleNamespace(client=client, headers=headers)


def test_untrusted_forwarded_header_is_ignored(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "0")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "1")

    assert auth_routes._client_ip(
        request_stub(forwarded="203.0.113.7, 198.51.100.20")
    ) == "192.0.2.10"


def test_one_trusted_hop_uses_rightmost_value_and_ignores_spoofed_prefix(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "1")

    result = auth_routes._client_ip(
        request_stub(forwarded="1.2.3.4, 9.9.9.9")
    )

    assert result == "9.9.9.9"


def test_two_trusted_hops_count_from_the_right(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "2")

    result = auth_routes._client_ip(
        request_stub(forwarded="203.0.113.7, 198.51.100.20, 192.0.2.8")
    )

    assert result == "198.51.100.20"


def test_short_forwarded_chain_falls_back_to_direct_address(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "2")

    assert auth_routes._client_ip(
        request_stub(forwarded="198.51.100.20")
    ) == "192.0.2.10"


def test_ipv6_address_is_normalized(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "1")

    result = auth_routes._client_ip(
        request_stub(forwarded="2001:0db8:0000:0000:0000:0000:0000:0001")
    )

    assert result == "2001:db8::1"


def test_invalid_selected_forwarded_value_falls_back_to_direct_address(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "1")

    assert auth_routes._client_ip(request_stub(forwarded="not-an-ip")) == "192.0.2.10"


def test_missing_forwarded_header_falls_back_to_direct_address(monkeypatch):
    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")

    assert auth_routes._client_ip(request_stub()) == "192.0.2.10"


def test_trusted_proxy_hops_defaults_and_is_bounded(monkeypatch):
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_HOPS", raising=False)
    assert config.auth_trusted_proxy_hops() == 1

    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "5")
    assert config.auth_trusted_proxy_hops() == 5

    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "0")
    assert config.auth_trusted_proxy_hops() == 1

    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "6")
    assert config.auth_trusted_proxy_hops() == 5

    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "invalid")
    assert config.auth_trusted_proxy_hops() == 1
