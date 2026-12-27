"""QA-04 (#54): behind a proxy one person's wrong passwords must not use up everyone's tries.

The TestClient's own address stands in for the proxy, which is what the socket shows.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ironwright import clientip, hosted
from ironwright.api import LOGIN_ATTEMPTS, harden
from ironwright.platform_api import create_platform_app

PASSWORD = "correct-horse-9"
HEADER = "x-real-ip"


@pytest.fixture()
def behind_proxy(meta_db):
    def build() -> TestClient:
        return TestClient(harden(create_platform_app()), client=("10.0.0.1", 5000), raise_server_exceptions=False)
    return build


def guess(c, i, ip=None, **extra):
    """A new email each time, so the lock per email never answers first."""
    headers = {**({HEADER: ip} if ip else {}), **extra}
    return c.post("/auth/login", json={"email": f"x{i}@a.example", "password": "wrong-horse-99"},
                  headers=headers).status_code


def test_one_clients_guesses_do_not_lock_out_another(behind_proxy, monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_CLIENT_IP_HEADER", HEADER)
    c = behind_proxy()
    r = c.post("/auth/signup", json={"email": "o@a.example", "password": PASSWORD, "org_name": "Acme"})
    assert r.status_code == 201
    assert [guess(c, i, "198.51.100.7") for i in range(LOGIN_ATTEMPTS + 1)] == [401] * LOGIN_ATTEMPTS + [429]
    r = c.post("/auth/login", json={"email": "o@a.example", "password": PASSWORD}, headers={HEADER: "203.0.113.9"})
    assert r.status_code == 200, r.text
    seen = c.get("/auth/sessions", headers={"authorization": f"Bearer {r.json()['token']}"}).json()
    assert "203.0.113.9" in {s["ip"] for s in seen}


def test_without_the_setting_no_header_counts(behind_proxy):
    c = behind_proxy()
    got = [guess(c, i, f"198.51.100.{i}", **{"x-forwarded-for": f"198.51.100.{i}"}) for i in range(LOGIN_ATTEMPTS + 1)]
    assert got[-1] == 429


@pytest.mark.parametrize("sent", [None, "", "not-an-address", "198.51.100.{i}, 10.0.0.1", "198.51.100.{i}:80"])
def test_a_header_that_is_not_one_address_counts_under_the_proxy(behind_proxy, monkeypatch, sent):
    monkeypatch.setenv("IRONWRIGHT_CLIENT_IP_HEADER", HEADER)
    c = behind_proxy()
    got = [guess(c, i, sent.format(i=i) if sent else sent) for i in range(LOGIN_ATTEMPTS + 1)]
    assert got[-1] == 429


def _scope(*sent: str, peer: str = "10.0.0.1") -> dict:
    return {"type": "http", "client": (peer, 1), "headers": [(HEADER.encode(), s.encode()) for s in sent]}


def test_a_repeated_header_is_not_trusted(monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_CLIENT_IP_HEADER", HEADER)
    assert clientip.of(_scope("198.51.100.7", "203.0.113.9")) == "10.0.0.1"


def test_one_ipv6_customer_is_one_bucket(monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_CLIENT_IP_HEADER", HEADER)
    a, b, other = (_scope(ip) for ip in ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", "2001:db8:1:3::1"))
    assert clientip.bucket(a) == clientip.bucket(b) != clientip.bucket(other)
    assert clientip.of(a) == "2001:db8:1:2::1", "the sessions list still shows the whole address"
    assert clientip.bucket(_scope("::ffff:198.51.100.7")) == "198.51.100.7"


def test_ipv4_on_a_dual_stack_socket_is_not_one_bucket():
    assert clientip.bucket(_scope(peer="::ffff:198.51.100.7")) == "198.51.100.7"


@pytest.mark.parametrize("name", ["X-Forwarded-For", "forwarded", "x real ip", "x-real-ip,cf-connecting-ip"])
def test_a_header_clients_can_write_stops_the_start(monkeypatch, name):
    monkeypatch.setenv("IRONWRIGHT_CLIENT_IP_HEADER", name)
    with pytest.raises(SystemExit, match="IRONWRIGHT_CLIENT_IP_HEADER"):
        hosted.check_posture()
