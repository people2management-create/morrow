"""A local forward proxy that is the browser's only way out.

Why this exists
---------------
``validate_url`` resolves a host with Python's resolver and refuses the ones that
answer with a loopback, private, link-local, or metadata address. Chromium then
resolves the *same* name again on its own, so a name that answered with a public
address during the check can answer with ``169.254.169.254`` a few milliseconds later
when the browser connects — a DNS rebinding / TOCTOU gap that the URL check alone
cannot close, and that also re-opens for redirects, subframes, and every subresource.

The fix is to remove the browser's DNS from the path entirely: Chromium is launched
with ``--proxy-server`` pointing here, and this proxy does the single lookup that the
policy was checked against and connects to exactly that address. If the name has two
public addresses, it tries only those. A refused target gets ``403`` and no socket is
opened. TLS is untouched — for CONNECT the proxy only carries bytes, so the
certificate chain is still verified end to end by Chromium against the real host name.

The route guard in ``browser_playwright.PlaywrightDriver`` stays as defence in depth:
it re-checks every request URL, including the ones this proxy allows.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
from typing import Any, Callable

from app.services.browser_session import UrlBlocked, resolve_public_ips

logger = logging.getLogger("morrow.browser.proxy")

# A tunnel is only opened to the ports a browser page legitimately uses. Anything else
# (SMTP, Redis, an internal admin port on a public host) is refused before connecting.
ALLOWED_TUNNEL_PORTS = frozenset({80, 443, 8080, 8443})
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_CLIENT_TIMEOUT = 30.0
MAX_HEAD_BYTES = 64 * 1024


class PinnedProxy:
    """A loopback HTTP/CONNECT proxy that connects only to policy-checked addresses."""

    def __init__(
        self,
        *,
        resolver: Callable[[str], list[str]] | None = None,
        allow_private: bool | None = None,
        allowed_ports: frozenset[int] | set[int] | None = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        client_timeout: float = DEFAULT_CLIENT_TIMEOUT,
    ) -> None:
        self._resolver = resolver
        self._allow_private = allow_private
        self._allowed_ports = frozenset(allowed_ports) if allowed_ports is not None else ALLOWED_TUNNEL_PORTS
        self._connect_timeout = connect_timeout
        self._client_timeout = client_timeout
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self.refused: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "PinnedProxy":
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        server.settimeout(0.25)
        self._server = server
        self._thread = threading.Thread(target=self._serve, name="morrow-browser-proxy", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stopping.set()
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    @property
    def port(self) -> int:
        server = self._server
        if server is None:
            raise RuntimeError("프록시가 시작되지 않았습니다.")
        return int(server.getsockname()[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "PinnedProxy":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- policy ------------------------------------------------------------

    def authorize(self, host: str, port: int) -> list[str]:
        """Addresses this proxy may connect to for ``host:port``; raises ``UrlBlocked``."""
        if port not in self._allowed_ports:
            raise UrlBlocked(f"허용되지 않은 포트({port})로는 연결하지 않습니다.")
        return resolve_public_ips(host, resolver=self._resolver, allow_private=self._allow_private)

    # -- serving -----------------------------------------------------------

    def _serve(self) -> None:
        while not self._stopping.is_set():
            server = self._server
            if server is None:
                return
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), name="morrow-browser-proxy-conn", daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(self._client_timeout)
            request = self._read_head(client)
            if request is None:
                return
            head, rest = request
            method, target, version, headers = _parse_head(head)
            if method == "CONNECT":
                host, port = _split_authority(target, default_port=443)
                addresses = self.authorize(host, port)
                upstream = self._connect(addresses, port)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\nProxy-Agent: morrow\r\n\r\n")
                _pipe(client, upstream)
                return
            host, port, origin_form = _split_absolute(target)
            addresses = self.authorize(host, port)
            upstream = self._connect(addresses, port)
            upstream.sendall(_rewrite_head(method, origin_form, version, headers))
            if rest:
                upstream.sendall(rest)
            _pipe(client, upstream)
        except UrlBlocked as exc:
            if len(self.refused) < 200:
                self.refused.append(str(exc))
            _send_status(client, 403, "Forbidden")
        except (OSError, ValueError):
            _send_status(client, 502, "Bad Gateway")
        except Exception:  # pragma: no cover - a proxy must never crash its server loop
            logger.debug("browser proxy connection failed", exc_info=False)
            _send_status(client, 502, "Bad Gateway")
        finally:
            for sock in (upstream, client):
                if sock is None:
                    continue
                try:
                    sock.close()
                except OSError:
                    pass

    def _read_head(self, client: socket.socket) -> tuple[bytes, bytes] | None:
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            try:
                chunk = client.recv(4096)
            except (socket.timeout, OSError):
                return None
            if not chunk:
                return None
            buffer += chunk
            if len(buffer) > MAX_HEAD_BYTES:
                raise ValueError("request head too large")
        head, _, rest = buffer.partition(b"\r\n\r\n")
        return head, rest

    def _connect(self, addresses: list[str], port: int) -> socket.socket:
        last_error: OSError | None = None
        for address in addresses:
            family = socket.AF_INET6 if ipaddress.ip_address(address.split("%", 1)[0]).version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(self._connect_timeout)
            try:
                sock.connect((address, port))
            except OSError as exc:
                last_error = exc
                sock.close()
                continue
            sock.settimeout(None)
            return sock
        raise last_error or OSError("연결할 주소가 없습니다.")


def _parse_head(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise ValueError("malformed request line")
    method, target, version = parts[0].upper(), parts[1], parts[2]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        name, _, value = line.partition(":")
        headers.append((name.strip(), value.strip()))
    return method, target, version, headers


def _split_authority(target: str, *, default_port: int) -> tuple[str, int]:
    authority = target.strip()
    if "@" in authority:  # userinfo has no business in a proxy target
        raise ValueError("userinfo is not allowed")
    if authority.startswith("["):  # [::1]:443 or [::1]
        end = authority.find("]")
        if end < 0:
            raise ValueError("malformed IPv6 authority")
        host = authority[1:end]
        remainder = authority[end + 1:]
        port_text = remainder[1:] if remainder.startswith(":") else ""
    else:
        host, _, port_text = authority.rpartition(":")
        if not host:  # no ":port" at all
            host, port_text = authority, ""
    host = host.strip().strip(".").lower()
    if not host:
        raise ValueError("missing host")
    if not port_text:
        return host, default_port
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("bad port")
    return host, port


def _split_absolute(target: str) -> tuple[str, int, str]:
    """Split ``http://host:port/path?q`` into host, port, and origin-form path."""
    from urllib.parse import urlsplit

    parts = urlsplit(target)
    if (parts.scheme or "").lower() != "http":
        raise ValueError("only absolute http targets are forwarded")
    if parts.username or parts.password:
        raise ValueError("userinfo is not allowed")
    host = (parts.hostname or "").strip(".").lower()
    if not host:
        raise ValueError("missing host")
    port = parts.port or 80
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, int(port), path


def _rewrite_head(method: str, origin_form: str, version: str, headers: list[tuple[str, str]]) -> bytes:
    lines = [f"{method} {origin_form} {version}"]
    for name, value in headers:
        if name.lower() in {"proxy-connection", "proxy-authorization", "connection"}:
            continue
        lines.append(f"{name}: {value}")
    # One request per proxy connection: after the first head this proxy only copies bytes,
    # so a kept-alive socket must not carry a second request for a host it never checked.
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _send_status(client: socket.socket, code: int, reason: str) -> None:
    try:
        client.sendall(
            f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii")
        )
    except OSError:
        pass


def _pipe(left: socket.socket, right: socket.socket) -> None:
    """Copy bytes both ways until both directions close."""

    def pump(source: socket.socket, destination: socket.socket) -> None:
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                destination.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, destination):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    forward = threading.Thread(target=pump, args=(left, right), daemon=True)
    backward = threading.Thread(target=pump, args=(right, left), daemon=True)
    forward.start()
    backward.start()
    forward.join()
    backward.join()


__all__ = ["ALLOWED_TUNNEL_PORTS", "PinnedProxy"]
