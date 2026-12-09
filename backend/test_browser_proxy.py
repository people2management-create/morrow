"""The browser proxy closes the DNS-rebinding (TOCTOU) gap for Chromium.

The URL check resolves a name once and decides on that answer; before this proxy,
Chromium then resolved the same name again and could land on a private or metadata
address. These tests pin the two properties that fix it:

1. a connection goes only to an address the policy was checked against (the proxy
   resolves once and connects to that result, never re-resolving the name), and
2. a target that resolves to — or is — a loopback/private address is refused before
   any socket is opened, for plain requests and for CONNECT tunnels alike.
"""

from __future__ import annotations

import http.server
import socket
import threading

import pytest

from app.services.browser_proxy import PinnedProxy
from app.services.browser_session import UrlBlocked, resolve_public_ips

UPSTREAM_HOST = "upstream.test"


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    seen_hosts: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        type(self).seen_hosts.append(self.headers.get("Host", ""))
        body = f"hello {self.path}".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # keep the test output clean
        return


def _serve(server) -> tuple[socket.socket, threading.Thread]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture
def upstream():
    _RecordingHandler.seen_hosts = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    _serve(server)
    try:
        yield server.server_address[1], _RecordingHandler.seen_hosts
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def echo_server():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    stop = threading.Event()

    def echo(client: socket.socket) -> None:
        try:
            while True:
                data = client.recv(4096)
                if not data:
                    break
                client.sendall(data)
        except OSError:
            pass
        finally:
            client.close()

    def accept_loop() -> None:
        server.settimeout(0.25)
        while not stop.is_set():
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=echo, args=(client,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    try:
        yield server.getsockname()[1]
    finally:
        stop.set()
        server.close()


def _proxy(*, addresses: dict[str, list[str]], allow_private: bool, ports=None) -> PinnedProxy:
    return PinnedProxy(
        resolver=lambda host: addresses.get(host, []),
        allow_private=allow_private,
        allowed_ports=ports,
        connect_timeout=3.0,
        client_timeout=3.0,
    ).start()


def _exchange(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
        sock.settimeout(3.0)
        sock.sendall(payload)
        chunks = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


# --- one lookup, one address --------------------------------------------------


def test_resolve_public_ips_returns_the_addresses_it_checked():
    assert resolve_public_ips("example.com", resolver=lambda host: ["93.184.216.34"]) == ["93.184.216.34"]
    with pytest.raises(UrlBlocked):
        resolve_public_ips("rebind.test", resolver=lambda host: ["10.0.0.5"])
    with pytest.raises(UrlBlocked):
        resolve_public_ips("mixed.test", resolver=lambda host: ["93.184.216.34", "169.254.169.254"])
    with pytest.raises(UrlBlocked):
        resolve_public_ips("nothing.test", resolver=lambda host: [])
    with pytest.raises(UrlBlocked):
        resolve_public_ips("127.0.0.1", resolver=lambda host: ["93.184.216.34"])
    with pytest.raises(UrlBlocked):
        resolve_public_ips("metadata.google.internal", resolver=lambda host: ["93.184.216.34"])


def test_a_plain_request_goes_to_the_pinned_address_and_keeps_the_host_name(upstream):
    upstream_port, seen_hosts = upstream
    proxy = _proxy(addresses={UPSTREAM_HOST: ["127.0.0.1"]}, allow_private=True, ports={upstream_port})
    try:
        response = _exchange(
            proxy.port,
            f"GET http://{UPSTREAM_HOST}:{upstream_port}/cart?x=1 HTTP/1.1\r\n"
            f"Host: {UPSTREAM_HOST}\r\n"  # a proxy adds its own hop header here
            "Proxy-Connection: keep-alive\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
    finally:
        proxy.stop()
    assert b"200" in response.split(b"\r\n", 1)[0]
    assert b"hello /cart?x=1" in response
    # The name the server saw is the real one, while the bytes went to the address the
    # policy approved — this is exactly what a rebinding answer could not change.
    assert seen_hosts == [UPSTREAM_HOST]


def test_a_name_that_resolves_to_a_private_address_is_refused_before_connecting(upstream):
    upstream_port, seen_hosts = upstream
    proxy = _proxy(addresses={UPSTREAM_HOST: ["127.0.0.1"]}, allow_private=False, ports={upstream_port})
    try:
        response = _exchange(
            proxy.port,
            f"GET http://{UPSTREAM_HOST}:{upstream_port}/ HTTP/1.1\r\n"
            f"Host: {UPSTREAM_HOST}\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.1 403")
    assert seen_hosts == []
    assert any("사설" in reason or "루프백" in reason for reason in proxy.refused)


def test_a_loopback_literal_is_refused_without_a_lookup(upstream):
    upstream_port, seen_hosts = upstream
    proxy = _proxy(addresses={}, allow_private=False)
    try:
        response = _exchange(
            proxy.port,
            f"GET http://127.0.0.1:{upstream_port}/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii"),
        )
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.1 403")
    assert seen_hosts == []


# --- tunnels ------------------------------------------------------------------


def test_connect_tunnels_only_to_the_pinned_address(echo_server):
    echo_port = echo_server
    proxy = _proxy(addresses={"secure.test": ["127.0.0.1"]}, allow_private=True, ports={echo_port})
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=3.0) as sock:
            sock.settimeout(3.0)
            sock.sendall(f"CONNECT secure.test:{echo_port} HTTP/1.1\r\nHost: secure.test\r\n\r\n".encode("ascii"))
            assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            sock.sendall(b"ping-through-tunnel")
            assert sock.recv(4096) == b"ping-through-tunnel"
    finally:
        proxy.stop()


def test_connect_refuses_a_target_that_resolves_private(echo_server):
    echo_port = echo_server
    proxy = _proxy(addresses={"secure.test": ["10.1.2.3"]}, allow_private=False, ports={echo_port})
    try:
        response = _exchange(proxy.port, f"CONNECT secure.test:{echo_port} HTTP/1.1\r\n\r\n".encode("ascii"))
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.1 403")


def test_connect_refuses_a_port_a_page_never_needs(upstream):
    upstream_port, _ = upstream
    proxy = _proxy(addresses={"secure.test": ["127.0.0.1"]}, allow_private=False)
    try:
        response = _exchange(proxy.port, f"CONNECT secure.test:{upstream_port} HTTP/1.1\r\n\r\n".encode("ascii"))
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.1 403")
    assert any("포트" in reason for reason in proxy.refused)


def test_the_proxy_closes_its_port_on_stop():
    proxy = _proxy(addresses={}, allow_private=False)
    port = proxy.port
    proxy.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1.0).close()


# --- chromium wiring ----------------------------------------------------------


def test_chromium_is_launched_so_every_connection_goes_through_the_proxy():
    from app.services.browser_playwright import chromium_launch_args

    args = chromium_launch_args("http://127.0.0.1:4321")
    assert "--proxy-server=http://127.0.0.1:4321" in args
    assert "--disable-quic" in args  # HTTP/3 over UDP would bypass the proxy
    assert "--proxy-bypass-list=<-loopback>" in args  # loopback must not be bypassed
    assert "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1" in args
    assert chromium_launch_args(None) == ["--disable-quic"]


def test_loopback_proxy_host_is_excluded_but_every_other_name_still_fails_to_resolve():
    """Chromium must reach its proxy without gaining a general resolver.

    ``MAP * ~NOTFOUND`` applies to the proxy's own host too, which made every
    navigation fail with ``net::ERR_PROXY_CONNECTION_FAILED``. The exclusion is the
    single loopback host the proxy listens on; the catch-all map stays, so any request
    that skips the proxy still resolves nothing.
    """
    from app.services.browser_playwright import chromium_launch_args

    args = chromium_launch_args("http://127.0.0.1:4321")
    rules = [arg for arg in args if arg.startswith("--host-resolver-rules=")]
    assert len(rules) == 1
    rule = rules[0].split("=", 1)[1]
    parts = [part.strip() for part in rule.split(",")]
    # The loopback proxy host is let through ...
    assert "EXCLUDE 127.0.0.1" in parts
    # ... and nothing else: the catch-all map is still there and no other host is exempt.
    assert "MAP * ~NOTFOUND" in parts
    assert [part for part in parts if part.startswith("EXCLUDE")] == ["EXCLUDE 127.0.0.1"]
    # The exclusion never widens into a general allow rule (no MAP to a real address).
    assert not [part for part in parts if part.startswith("MAP") and part != "MAP * ~NOTFOUND"]


class _FakePage:
    def __init__(self) -> None:
        self.events: list[str] = []

    def set_default_timeout(self, value: int) -> None:
        self.events.append("timeout")

    def set_default_navigation_timeout(self, value: int) -> None:
        self.events.append("nav-timeout")

    def on(self, event: str, handler) -> None:
        self.events.append(f"on:{event}")


class _FakeBrowser:
    def __init__(self, launches: list[dict]) -> None:
        self.launches = launches

    def new_context(self, **kwargs) -> "_FakeBrowser":
        return self

    def route(self, pattern: str, handler) -> None:
        return None

    def new_page(self) -> _FakePage:
        return _FakePage()

    def close(self) -> None:
        return None


class _FakePlaywright:
    def __init__(self, launches: list[dict]) -> None:
        self.launches = launches
        self.chromium = self

    def launch(self, **kwargs) -> _FakeBrowser:
        self.launches.append(kwargs)
        return _FakeBrowser(self.launches)

    def stop(self) -> None:
        return None


def _install_fake_playwright(monkeypatch, launches: list[dict]) -> None:
    import sys
    import types

    module = types.ModuleType("playwright.sync_api")

    class _Starter:
        def start(self) -> _FakePlaywright:
            return _FakePlaywright(launches)

    module.sync_playwright = _Starter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)


def test_the_driver_launches_chromium_behind_the_proxy_and_stops_it_on_close(monkeypatch):
    from app.services import browser_playwright

    launches: list[dict] = []
    _install_fake_playwright(monkeypatch, launches)
    started: list[str] = []
    stopped: list[str] = []

    class _FakePinnedProxy:
        url = "http://127.0.0.1:5555"

        def start(self) -> "_FakePinnedProxy":
            started.append(self.url)
            return self

        def stop(self) -> None:
            stopped.append(self.url)

    monkeypatch.setattr(browser_playwright, "PinnedProxy", _FakePinnedProxy)
    driver = browser_playwright.PlaywrightDriver()
    try:
        assert started == ["http://127.0.0.1:5555"]
        args = launches[0]["args"]
        assert "--proxy-server=http://127.0.0.1:5555" in args
        assert "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1" in args
    finally:
        driver.close()
    assert stopped == ["http://127.0.0.1:5555"]


def test_every_request_is_also_rechecked_against_the_url_policy():
    """The proxy is the only way out; the route guard stays as a second check."""
    from app.services import browser_playwright

    driver = object.__new__(browser_playwright.PlaywrightDriver)  # no browser needed

    class _Request:
        def __init__(self, url: str, resource_type: str = "document") -> None:
            self.url = url
            self.resource_type = resource_type

    class _Route:
        def __init__(self, url: str, resource_type: str = "document") -> None:
            self.request = _Request(url, resource_type)
            self.aborted = False
            self.continued = False

        def abort(self) -> None:
            self.aborted = True

        def continue_(self) -> None:
            self.continued = True

    metadata = _Route("http://169.254.169.254/latest/meta-data/", resource_type="xhr")
    driver._guard_request(metadata)
    assert metadata.aborted and not metadata.continued

    subframe = _Route("http://192.168.0.10/frame", resource_type="sub_frame")
    driver._guard_request(subframe)
    assert subframe.aborted

    redirect_hop = _Route("http://[::1]:8080/", resource_type="document")
    driver._guard_request(redirect_hop)
    assert redirect_hop.aborted

    public = _Route("http://93.184.216.34/index.html")
    driver._guard_request(public)
    assert public.continued and not public.aborted

    inline = _Route("data:image/png;base64,AAAA", resource_type="image")
    driver._guard_request(inline)
    assert inline.continued


def test_no_browser_is_launched_when_the_proxy_cannot_start(monkeypatch):
    from app.services import browser_playwright
    from app.services.browser_session import BrowserError

    launches: list[dict] = []
    _install_fake_playwright(monkeypatch, launches)

    class _BrokenProxy:
        def start(self):
            raise OSError("cannot bind")

        def stop(self) -> None:
            return None

    monkeypatch.setattr(browser_playwright, "PinnedProxy", _BrokenProxy)
    with pytest.raises(BrowserError):
        browser_playwright.PlaywrightDriver()
    assert launches == []


def test_forwarded_requests_force_connection_close_so_one_socket_cannot_carry_a_second_host():
    from app.services.browser_proxy import _rewrite_head

    head = _rewrite_head(
        "GET", "/x", "HTTP/1.1",
        [("Host", "example.com"), ("Connection", "keep-alive"), ("Proxy-Connection", "keep-alive")],
    ).decode("latin-1")
    assert "Connection: close" in head
    assert "keep-alive" not in head.lower()


def test_rotation_script_never_prints_key_characters(monkeypatch, capsys):
    from cryptography.fernet import Fernet
    from scripts import rotate_vault_keys

    new, old = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setenv("VAULT_ENCRYPTION_KEYS", f"{new},{old}")
    monkeypatch.setattr(rotate_vault_keys.vault, "rotate_key_material",
                        lambda **kw: {"rows": 0, "rotated": 0, "already_current": 0, "failed": 0})
    assert rotate_vault_keys.main(["--check"]) == 0
    output = capsys.readouterr()
    assert new[:6] not in output.out + output.err and old[:6] not in output.out + output.err
