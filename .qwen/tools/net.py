"""Tiny HTTP GET. No third-party deps."""
from __future__ import annotations

import ssl
import http.client
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit
import threading
import urllib.error
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


# Separate from the smaller feed limit in get(): original article pages may
# include substantial markup, but must still be bounded while being read.
PUBLIC_MAX_BYTES = 2 * 1024 * 1024
_state = threading.local()


def last_request() -> dict:
    return getattr(_state, "request", {})


def get(
    url: str,
    timeout: int = 8,
    referer: str | None = None,
    accept: str = "application/json, application/rss+xml, application/xml, text/html;q=0.8, */*;q=0.5",
) -> tuple[int, bytes, str]:
    _state.request = {}
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": accept,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7",
            "Referer": referer or (url.rsplit("/", 1)[0] + "/"),
        },
        method="GET",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read(400_001)
            if len(raw) > 400_000:
                _state.request = {"status": "too_large", "http": resp.status}
                return 0, b"", "response exceeds 400000 bytes"
            _state.request = {"status": "ok", "http": resp.status, "final_url": resp.geturl()}
            return resp.status, raw, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        _state.request = {"status": "http_error", "http": e.code}
        return e.code, e.read(2000) if e.fp else b"", str(e.reason)
    except Exception as exc:
        _state.request = {"status": "network_error", "error": type(exc).__name__}
        return 0, b"", ""


def decode(raw: bytes, ctype: str = "") -> str:
    low = (ctype or "").lower()
    if "gbk" in low or "gb2312" in low or "gb18030" in low:
        return raw.decode("gbk", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")


def get_public(url: str, timeout: int = 8, *, https_only: bool = False, max_bytes: int = PUBLIC_MAX_BYTES) -> tuple[int, bytes, str]:
    """Fetch bounded public HTTP(S) pages; pin checked DNS addresses on every redirect."""
    _state.request = {}
    current = url
    try:
        for _ in range(6):
            parsed = urlsplit(current)
            if https_only and (parsed.scheme.lower() != "https" or parsed.port not in (None, 443)):
                raise ValueError("expected public HTTPS on port 443")
            if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password
                    or any(ch.isspace() or ord(ch) < 32 for ch in current)):
                raise ValueError("unsafe URL")
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(row[4][0] for row in addresses))
            if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
                raise ValueError("non-public destination")
            # Pin the validated address rather than asking the HTTP client to resolve again.
            if parsed.scheme.lower() == "https":
                class PinnedHTTPS(http.client.HTTPSConnection):
                    def connect(self):
                        sock = socket.create_connection((ips[0], port), timeout=self.timeout)
                        self.sock = self._context.wrap_socket(sock, server_hostname=parsed.hostname)
                conn = PinnedHTTPS(parsed.hostname, port=port, timeout=timeout, context=ssl.create_default_context())
            else:
                class PinnedHTTP(http.client.HTTPConnection):
                    def connect(self):
                        self.sock = socket.create_connection((ips[0], port), timeout=self.timeout)
                conn = PinnedHTTP(parsed.hostname, port=port, timeout=timeout)
            try:
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html, text/plain;q=0.9, */*;q=0.1",
                                                   "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7",
                                                   "Accept-Encoding": "identity"})
                response = conn.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("redirect without location")
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    _state.request = {"status": "http_error", "http": response.status, "final_url": current}
                    return response.status, b"", response.getheader("Content-Type", "")
                encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
                if encoding != "identity":
                    raise ValueError("compressed response not accepted")
                size = response.getheader("Content-Length")
                if size and int(size) > max_bytes:
                    raise ValueError(f"response exceeds {max_bytes} bytes")
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError(f"response exceeds {max_bytes} bytes")
                _state.request = {"status": "ok", "http": response.status, "final_url": current}
                return response.status, raw, response.getheader("Content-Type", "")
            finally:
                conn.close()
        raise ValueError("too many redirects")
    except Exception as exc:
        _state.request = {"status": "network_error", "error": type(exc).__name__, "detail": str(exc)}
        return 0, b"", ""
