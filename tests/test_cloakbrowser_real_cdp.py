"""Real Playwright Async API + real headless Chromium CDP integration tests (H06-H08).

Uses local loopback synthetic HTTP fixtures and a locally launched headless Chromium CDP process.
Never contacts external websites or real third-party services.
"""

from __future__ import annotations

import asyncio
import glob
import gzip
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

import httpx
import pytest
from seekbell.collectors.base import FetchRequest
from seekbell.collectors.cloakbrowser_engine import CloakBrowserEngine
from seekbell.collectors.rss import parse_rss
from seekbell.domain.errors import SourceFailure

from tests.rss_samples import rss


@pytest.fixture(autouse=True)
def forbid_external_network(monkeypatch):
    """Allow strictly loopback for local Chromium CDP & test servers; still block external hosts."""
    original_connect = socket.socket.connect

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) and address else ""
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise AssertionError(
                    f"Real CDP tests may only connect to loopback, not external host {host!r}"
                )
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def _find_chromium_binary() -> str | None:
    env_bin = os.environ.get("SEEKBELL_REAL_CHROMIUM_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    candidates: list[str] = []
    cache_roots = [
        Path.home() / ".cache" / "ms-playwright",
        Path("/ms-playwright"),
    ]
    pw_browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if pw_browsers:
        cache_roots.insert(0, Path(pw_browsers))

    for root in cache_roots:
        if not root.exists():
            continue
        for pattern in (
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
            "chromium-*/chrome-linux*/chrome",
        ):
            candidates.extend(sorted(glob.glob(str(root / pattern)), reverse=True))

    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    for path in candidates:
        if Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return None


def _ensure_playwright_node_driver_usable(monkeypatch: pytest.MonkeyPatch | None = None) -> None:
    """Fallback to system `node` if bundled driver node lacks libatomic.so.1 on dev host."""
    if os.environ.get("PLAYWRIGHT_NODEJS_PATH"):
        return
    try:
        import playwright

        bundled = Path(playwright.__file__).resolve().parent / "driver" / "node"
        if bundled.is_file():
            probe = subprocess.run(
                [str(bundled), "--version"],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0:
                return
    except Exception:
        return
    sys_node = shutil.which("node")
    if sys_node:
        if monkeypatch is not None:
            monkeypatch.setenv("PLAYWRIGHT_NODEJS_PATH", sys_node)
        else:
            os.environ["PLAYWRIGHT_NODEJS_PATH"] = sys_node


class _LocalChromiumCDP:
    """Manages a local headless Chromium process with CDP enabled on 127.0.0.1."""

    def __init__(self, binary: str, port: int | None = None):
        self.binary = binary
        self.port: int = int(port) if port else 0
        self.proc: subprocess.Popen | None = None
        self._profile_dir: tempfile.TemporaryDirectory | None = None

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _discover_bound_port(self, profile_dir: Path, stderr_path: Path) -> int:
        active_port = profile_dir / "DevToolsActivePort"
        if active_port.is_file():
            with suppress(OSError, ValueError):
                lines = active_port.read_text(encoding="utf-8", errors="replace").splitlines()
                if lines and lines[0].strip().isdigit():
                    bound = int(lines[0].strip())
                    if bound > 0:
                        return bound
        if stderr_path.is_file():
            with suppress(OSError, ValueError):
                stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"DevTools listening on ws://[^\s:]+:(\d+)/", stderr_text)
                if match:
                    bound = int(match.group(1))
                    if bound > 0:
                        return bound
        return 0

    async def start(self) -> None:
        self._profile_dir = tempfile.TemporaryDirectory(prefix="seekbell-cdp-")
        profile_path = Path(self._profile_dir.name)
        stderr_path = profile_path / "stderr.log"
        headless_flag = (
            "--headless" if "headless-shell" in Path(self.binary).name else "--headless=new"
        )
        with stderr_path.open("wb") as stderr_file:
            self.proc = subprocess.Popen(
                [
                    self.binary,
                    headless_flag,
                    f"--remote-debugging-port={self.port}",
                    "--remote-debugging-address=127.0.0.1",
                    f"--user-data-dir={self._profile_dir.name}",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-component-update",
                    "--disable-background-timer-throttling",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
            )
        deadline = time.monotonic() + 30.0
        async with httpx.AsyncClient(trust_env=False) as client:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    err_text = ""
                    with suppress(Exception):
                        err_text = stderr_path.read_text(encoding="utf-8", errors="replace")[:400]
                    code = self.proc.returncode
                    self.stop()
                    raise RuntimeError(
                        f"Chromium ({self.binary}) exited early with code {code}: {err_text}"
                    )
                if self.port == 0:
                    discovered = self._discover_bound_port(profile_path, stderr_path)
                    if discovered > 0:
                        self.port = discovered
                if self.port > 0:
                    try:
                        resp = await client.get(f"{self.cdp_url}/json/version", timeout=1.0)
                        if resp.status_code == 200 and resp.json().get("webSocketDebuggerUrl"):
                            return
                    except Exception:
                        pass
                await asyncio.sleep(0.1)
        err_text = ""
        with suppress(Exception):
            err_text = stderr_path.read_text(encoding="utf-8", errors="replace")[-600:]
        self.stop()
        raise RuntimeError(
            f"Timed out waiting for local Chromium CDP /json/version "
            f"(binary={self.binary}, port={self.port}): {err_text}"
        )

    async def page_targets(self) -> list[dict]:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(f"{self.cdp_url}/json/list", timeout=2.0)
            resp.raise_for_status()
            return [t for t in resp.json() if t.get("type") == "page"]

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            with suppress(Exception):
                self.proc.wait(timeout=5)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                with suppress(Exception):
                    self.proc.wait(timeout=5)
        self.proc = None
        if self._profile_dir is not None:
            with suppress(Exception):
                self._profile_dir.cleanup()
            self._profile_dir = None


class _LocalTestHttpServer:
    """Authorized local synthetic HTTP server for real Chromium CDP tests."""

    def __init__(self, *, forbidden_port: int = 0):
        self.forbidden_port = forbidden_port
        self.requests: list[str] = []
        self.chunked_chunks_sent: int = 0
        self.chunked_disconnected_early: bool = False
        self.slow_started = asyncio.Event()
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self.server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.read(8192), timeout=2.0)
            if not raw:
                return
            lines = raw.decode("latin1", errors="ignore").splitlines()
            first = lines[0]
            parts = first.split(" ")
            path = parts[1] if len(parts) > 1 else "/"
            route_path = path.split("?", 1)[0]
            req_headers: dict[str, str] = {}
            for header_line in lines[1:]:
                if ":" in header_line:
                    k, v = header_line.split(":", 1)
                    req_headers[k.strip().lower()] = v.strip()
            self.requests.append(path)

            if path == "/rss.xml":
                body = rss(
                    [
                        {
                            "id": 9901,
                            "title": "Real CDP RSS Entry",
                            "author": "alice",
                            "category": "tech",
                            "summary": "Verified over live Chromium CDP",
                        }
                    ]
                )
                await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
            elif path == "/hotlist.json":
                body = json.dumps(
                    {
                        "updated_at": 1700000000,
                        "items": [{"id": "h1", "title": "Real CDP Hotlist", "rank": 1}],
                    }
                ).encode()
                await self._send_fixed(writer, 200, "application/json; charset=utf-8", body)
            elif path == "/dynamic-security":
                html = (
                    "<!doctype html><html><head><title>Dynamic</title>"
                    '<script src="/allowed.js"></script>'
                    "</head><body>"
                    '<img src="/blocked.png" alt="blocked">'
                    "<script>"
                    "try { window.open('/popup-child', '_blank'); } catch (e) {}"
                    f"fetch('http://127.0.0.1:{self.forbidden_port}/forbidden').catch(() => {{}});"
                    "</script>"
                    "<p>Dynamic content</p></body></html>"
                ).encode()
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/allowed.js":
                await self._send_fixed(
                    writer, 200, "application/javascript", b"window.__allowed = true;"
                )
            elif path == "/popup-child":
                await self._send_fixed(
                    writer, 200, "text/html; charset=utf-8", b"<html><body>popup</body></html>"
                )
            elif path == "/blocked.png":
                await self._send_fixed(writer, 200, "image/png", b"\x89PNG\r\n\x1a\n")
            elif path == "/redirect-to-forbidden":
                resp = (
                    b"HTTP/1.1 302 Found\r\n"
                    + f"Location: http://127.0.0.1:{self.forbidden_port}/secret\r\n".encode()
                    + b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif path == "/near-limit.xml":
                prefix = (
                    b'<?xml version="1.0"?><rss version="2.0"><channel>'
                    b"<title>N</title><item><title>OK</title><description>"
                )
                suffix = b"</description></item></channel></rss>"
                pad = (128 * 1024) - len(prefix) - len(suffix)
                body = prefix + (b"A" * pad) + suffix
                await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
            elif path == "/oversize-cl.xml":
                body = b'<?xml version="1.0"?><rss>' + (b"X" * (200 * 1024)) + b"</rss>"
                await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
            elif path == "/oversize-chunked.xml":
                self.chunked_chunks_sent = 0
                self.chunked_disconnected_early = False
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/rss+xml; charset=utf-8\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: close\r\n\r\n"
                )
                await writer.drain()
                chunk = b"<item>" + (b"C" * (16 * 1024)) + b"</item>"
                for idx in range(20):
                    try:
                        writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                        await writer.drain()
                        self.chunked_chunks_sent = idx + 1
                        await asyncio.sleep(0.025)
                    except (ConnectionResetError, BrokenPipeError, OSError):
                        self.chunked_disconnected_early = True
                        return
                with suppress(OSError):
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            elif path == "/oversize-gzip.xml":
                raw_xml = b'<?xml version="1.0"?><rss>' + (b"G" * (256 * 1024)) + b"</rss>"
                gz = gzip.compress(raw_xml)
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/rss+xml; charset=utf-8\r\n"
                    b"Content-Encoding: gzip\r\n"
                    + f"Content-Length: {len(gz)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + gz
                )
                writer.write(resp)
                await writer.drain()
            elif path == "/slow-cancel.xml":
                self.slow_started.set()
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/rss+xml; charset=utf-8\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: close\r\n\r\n"
                )
                await writer.drain()
                chunk = b'<?xml version="1.0"?><rss><channel>'
                writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                await writer.drain()
                for _ in range(100):
                    await asyncio.sleep(0.05)
                    try:
                        writer.write(b"1\r\n \r\n")
                        await writer.drain()
                    except OSError:
                        return
            elif path == "/meta-refresh-rss":
                html = (
                    "<!doctype html><html><head>"
                    '<meta http-equiv="refresh" content="0; url=/rss.xml">'
                    "</head><body>Redirecting…</body></html>"
                ).encode()
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/js-redirect-json":
                html = (
                    b"<!doctype html><html><head><title>Loading</title></head><body>"
                    b"<script>setTimeout(() => "
                    b"window.location.replace('/hotlist.json'), 80);</script>"
                    b"</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/async-render-json":
                html = (
                    b"<!doctype html><html><head></head><body><pre></pre>"
                    b"<script>"
                    b"fetch('/hotlist.json').then(r => r.text()).then(t => {"
                    b"  document.querySelector('pre').textContent = t;"
                    b"  document.querySelector('script').remove();"
                    b"});"
                    b"</script></body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/js-redirect-forbidden":
                html = (
                    "<!doctype html><html><head></head><body>"
                    "<script>"
                    f"window.location.replace('http://127.0.0.1:{self.forbidden_port}/secret');"
                    "</script></body></html>"
                ).encode()
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/bom-rss.xml":
                body = b"\xef\xbb\xbf" + rss(
                    [
                        {
                            "id": 9902,
                            "title": "BOM RSS Entry",
                            "author": "bob",
                            "summary": "With UTF-8 BOM",
                        }
                    ]
                )
                await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
            elif path == "/challenge-403":
                html = (
                    b"<!doctype html><html><head><title>Just a moment...</title></head>"
                    b"<body>Checking your browser before accessing.</body></html>"
                )
                resp = (
                    b"HTTP/1.1 403 Forbidden\r\n"
                    b"Content-Type: text/html; charset=utf-8\r\n"
                    b"Retry-After: 30\r\n"
                    + f"Content-Length: {len(html)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + html
                )
                writer.write(resp)
                await writer.drain()
            elif path == "/client-redirect-oversize":
                html = (
                    "<!doctype html><html><head>"
                    '<meta http-equiv="refresh" content="0; url=/oversize-cl.xml">'
                    "</head><body>Redirecting to large feed…</body></html>"
                ).encode()
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/intermediate-403-to-rss":
                html = (
                    b"<!doctype html><html><head><title>Just a moment...</title></head>"
                    b"<body><script>"
                    b"setTimeout(() => window.location.replace('/rss.xml'), 250);"
                    b"</script></body></html>"
                )
                resp = (
                    b"HTTP/1.1 403 Forbidden\r\n"
                    b"Content-Type: text/html; charset=utf-8\r\n"
                    b"cf-mitigated: challenge\r\n"
                    + f"Content-Length: {len(html)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + html
                )
                writer.write(resp)
                await writer.drain()
            elif path == "/slow-js-redirect-json":
                # Delayed longer than old 3s/5s caps to prove full fetch_timeout is respected.
                html = (
                    b"<!doctype html><html><head><title>Preparing feed</title></head>"
                    b"<body><script>"
                    b"setTimeout(() => window.location.replace('/hotlist.json'), 3600);"
                    b"</script></body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif path == "/hanging-challenge-403":
                html = (
                    b"<!doctype html><html><head><title>Just a moment...</title></head>"
                    b"<body><script>window.__stalled = true;</script>"
                    b"Checking your browser before accessing.</body></html>"
                )
                resp = (
                    b"HTTP/1.1 403 Forbidden\r\n"
                    b"Content-Type: text/html; charset=utf-8\r\n"
                    b"cf-mitigated: challenge\r\n"
                    b"Retry-After: 45\r\n"
                    + f"Content-Length: {len(html)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + html
                )
                writer.write(resp)
                await writer.drain()
            elif path == "/challenge-title-json":
                payload = json.dumps(
                    {"items": [{"id": 77, "title": "Just a moment... cf-chl-opt discussion"}]}
                ).encode("utf-8")
                await self._send_fixed(writer, 200, "application/json; charset=utf-8", payload)
            elif route_path == "/slow-rss.xml":
                await asyncio.sleep(0.2)
                body = rss(
                    [
                        {
                            "id": 9903,
                            "title": "Redirected 307 RSS Entry",
                            "author": "carol",
                            "category": "tech",
                            "summary": "Delivered after HTTP 307 redirect",
                        }
                    ]
                )
                await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
            elif route_path == "/slow-hotlist.json":
                await asyncio.sleep(0.2)
                body = json.dumps(
                    {
                        "updated_at": 1700000100,
                        "items": [{"id": "h307", "title": "Redirected 307 Hotlist", "rank": 1}],
                    }
                ).encode()
                await self._send_fixed(writer, 200, "application/json; charset=utf-8", body)
            elif route_path == "/redirect-307-rss":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /slow-rss.xml?token=SECRET_RSS_TOKEN\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-plain-rss":
                body = b"Temporary Redirect"
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /slow-rss.xml\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-json":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /slow-hotlist.json?token=SECRET_JSON_TOKEN\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-chain-rss":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /redirect-307-rss\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-cookie-same":
                if "sb_pass=1" in req_headers.get("cookie", ""):
                    await asyncio.sleep(0.12)
                    body = rss(
                        [
                            {
                                "id": 9904,
                                "title": "Cookie 307 RSS Entry",
                                "author": "dave",
                                "summary": "Delivered after same-URL 307 + Set-Cookie",
                            }
                        ]
                    )
                    await self._send_fixed(writer, 200, "application/rss+xml; charset=utf-8", body)
                else:
                    resp = (
                        b"HTTP/1.1 307 Temporary Redirect\r\n"
                        b"Location: /redirect-307-cookie-same\r\n"
                        b"Set-Cookie: sb_pass=1; Path=/\r\n"
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    writer.write(resp)
                    await writer.drain()
            elif route_path == "/redirect-307-to-js-rss":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /js-redirect-rss\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/js-redirect-rss":
                html = (
                    b"<!doctype html><html><head><title>Loading</title></head><body>"
                    b"<script>setTimeout(() => "
                    b"window.location.replace('/slow-rss.xml'), 60);</script>"
                    b"</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif route_path == "/redirect-307-to-403-to-307-json":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /intermediate-403-to-307-json\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/intermediate-403-to-307-json":
                html = (
                    b"<!doctype html><html><head><title>Just a moment...</title></head>"
                    b"<body><script>"
                    b"setTimeout(() => window.location.replace('/redirect-307-json'), 80);"
                    b"</script></body></html>"
                )
                resp = (
                    b"HTTP/1.1 403 Forbidden\r\n"
                    b"Content-Type: text/html; charset=utf-8\r\n"
                    b"cf-mitigated: challenge\r\n"
                    + f"Content-Length: {len(html)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + html
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-to-challenge-403":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /challenge-403\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/js-then-307-rss":
                html = (
                    b"<!doctype html><html><head></head><body>"
                    b"<script>setTimeout(() => "
                    b"window.location.replace('/redirect-307-rss'), 60);</script>"
                    b"</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif route_path == "/ext-js-then-307-rss":
                html = (
                    b'<!doctype html><html><head><script src="/nav-307.js"></script></head>'
                    b"<body>Loading...</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif route_path == "/nav-307.js":
                js = b"setTimeout(() => window.location.replace('/redirect-307-plain-rss'), 60);"
                await self._send_fixed(writer, 200, "application/javascript", js)
            elif route_path == "/form-post-307-rss":
                html = (
                    b"<!doctype html><html><body>"
                    b'<form id="f" method="POST" action="/post-307-target"></form>'
                    b'<script>document.getElementById("f").submit();</script>'
                    b"</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif route_path == "/post-307-target":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /slow-rss.xml\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-no-location":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/redirect-307-loop":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    b"Location: /redirect-307-loop?secret=LOOP_SECRET\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            elif route_path == "/js-then-307-loop":
                html = (
                    b"<!doctype html><html><body>"
                    b"<script>setTimeout(() => "
                    b"window.location.replace('/redirect-307-loop'), 50);</script>"
                    b"</body></html>"
                )
                await self._send_fixed(writer, 200, "text/html; charset=utf-8", html)
            elif route_path == "/redirect-307-forbidden":
                resp = (
                    b"HTTP/1.1 307 Temporary Redirect\r\n"
                    + (
                        f"Location: http://127.0.0.1:{self.forbidden_port}"
                        "/secret?secret=FORBIDDEN_SECRET\r\n"
                    ).encode()
                    + b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                writer.write(resp)
                await writer.drain()
            else:
                await self._send_fixed(writer, 404, "text/plain", b"not found")
        except Exception:
            pass
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    async def _send_fixed(
        writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes
    ) -> None:
        resp = (
            f"HTTP/1.1 {status} OK\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + body
        writer.write(resp)
        await writer.drain()


def _require_chromium_binary() -> str:
    binary = _find_chromium_binary()
    if binary:
        return binary
    if os.environ.get("SEEKBELL_REQUIRE_REAL_BROWSER") == "1":
        pytest.fail(
            "SEEKBELL_REQUIRE_REAL_BROWSER=1 is set, but no local Chromium binary was found!"
        )
    pytest.skip("No local Chromium binary found (set SEEKBELL_REQUIRE_REAL_BROWSER=1 to enforce)")


async def _wait_for_target_baseline(cdp: _LocalChromiumCDP, baseline: int) -> list[dict]:
    deadline = time.monotonic() + 3.0
    targets = await cdp.page_targets()
    while len(targets) > baseline and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        targets = await cdp.page_targets()
    return targets


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_rss_json_and_engine_check(monkeypatch):
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        srv = _LocalTestHttpServer()
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Real CDP engine check returns live Chromium version and Playwright version
            chk = await eng.check(cfg)
            assert chk.status == "ok"
            assert chk.browser_version and "Chrome" in chk.browser_version
            assert chk.client_version

            # 2. Normal synthetic RSS fetch + parse via existing RSS parser
            rss_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/rss.xml",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert rss_res.status_code == 200
            feed = parse_rss(rss_res.body)
            assert len(feed.entries) == 1
            assert feed.entries[0].title == "Real CDP RSS Entry"
            assert feed.entries[0].author == "alice"

            # 3. Normal synthetic JSON hotlist fetch
            json_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/hotlist.json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert json_res.status_code == 200
            payload = json.loads(json_res.body.decode("utf-8"))
            assert payload["items"][0]["title"] == "Real CDP Hotlist"

            # 4. Zero leaked browser pages/contexts, slot released, remote Chromium still alive
            assert eng._active == 0
            assert cdp.proc is not None and cdp.proc.poll() is None
            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets
        finally:
            await eng.aclose()
            await srv.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_dynamic_page_popups_subresources_and_redirects(monkeypatch):
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        forbidden = _LocalTestHttpServer()
        await forbidden.start()
        srv = _LocalTestHttpServer(forbidden_port=forbidden.port)
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        prod_eng = CloakBrowserEngine(allow_local_targets=False)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Dynamic JS page triggers window.open popup, normal same-origin script & image
            #    subresources (now allowed under normal browser lifecycle), and blocked cross-port
            #    internal SSRF fetch (strictly blocked).
            with pytest.raises(SourceFailure) as exc:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/dynamic-security",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            # Primary page stayed alive and reached HTML validation (NOT cdp_connect_failed!)
            assert exc.value.code == "unexpected_content_type"
            assert "/allowed.js" in srv.requests
            assert "/blocked.png" in srv.requests
            assert forbidden.requests == []
            assert eng._active == 0
            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets

            # 2. Server-side 302 redirect to forbidden local port is intercepted & never reached
            with pytest.raises(SourceFailure) as redir_exc:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/redirect-to-forbidden",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert redir_exc.value.code == "http_302"
            assert forbidden.requests == []
            assert eng._active == 0

            # 3. Default production engine (allow_local_targets=False) blocks local target entirely
            srv.requests.clear()
            with pytest.raises(SourceFailure):
                await prod_eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/rss.xml",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert srv.requests == []
            assert prod_eng._active == 0
        finally:
            await prod_eng.aclose()
            await eng.aclose()
            await srv.stop()
            await forbidden.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_oversize_chunked_gzip_and_cancel_boundaries(monkeypatch):
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        srv = _LocalTestHttpServer()
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        limit = 128 * 1024
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Exact limit (128 KiB) succeeds cleanly
            ok = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/near-limit.xml",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                    max_bytes=limit,
                ),
                cfg,
            )
            assert len(ok.body) == limit
            assert eng._active == 0

            # 2. Oversize Content-Length -> rejected as response_too_large
            with pytest.raises(SourceFailure) as exc_cl:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/oversize-cl.xml",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=limit,
                    ),
                    cfg,
                )
            assert exc_cl.value.code == "response_too_large"
            assert eng._active == 0

            # 3. Oversize chunked response (no Content-Length) -> rejected & aborted early!
            with pytest.raises(SourceFailure) as exc_chunked:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/oversize-chunked.xml",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=limit,
                    ),
                    cfg,
                )
            assert exc_chunked.value.code == "response_too_large"
            assert srv.chunked_chunks_sent < 20, (
                f"Expected early abort before all 20 chunks, sent={srv.chunked_chunks_sent}"
            )
            assert eng._active == 0

            # 4. Oversize gzip response (wire size tiny, uncompressed 256 KiB > 128 KiB) -> rejected
            with pytest.raises(SourceFailure) as exc_gz:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/oversize-gzip.xml",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=limit,
                    ),
                    cfg,
                )
            assert exc_gz.value.code == "response_too_large"
            assert eng._active == 0

            # 5. Mid-stream cancel on slow chunked response -> CancelledError, cleanup & recovery
            srv.slow_started.clear()
            cancel_task = asyncio.create_task(
                eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/slow-cancel.xml",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=limit,
                    ),
                    cfg,
                )
            )
            await asyncio.wait_for(srv.slow_started.wait(), timeout=5.0)
            await asyncio.sleep(0.08)
            cancel_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cancel_task, timeout=5.0)
            assert cancel_task.cancelled()
            assert eng._active == 0

            # Verify zero leaked tabs and engine remains immediately healthy for next fetch
            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets
            recovered = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/rss.xml",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert recovered.status_code == 200
            assert b"Real CDP RSS Entry" in recovered.body
            assert eng._active == 0
        finally:
            await eng.aclose()
            await srv.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_dynamic_navigation_redirects_bom_and_challenge_boundaries(monkeypatch):
    """Verify real Chromium CDP handles meta/JS redirects, async DOM, BOM & 403 challenge."""
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        forbidden = _LocalTestHttpServer()
        await forbidden.start()
        srv = _LocalTestHttpServer(forbidden_port=forbidden.port)
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Meta-refresh same-origin redirect -> final RSS parsed cleanly
            meta_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/meta-refresh-rss",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert meta_res.status_code == 200
            assert parse_rss(meta_res.body).entries[0].title == "Real CDP RSS Entry"

            # 2. JS location.replace same-origin redirect -> final JSON parsed cleanly
            js_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/js-redirect-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert js_res.status_code == 200
            assert json.loads(js_res.body.decode())["items"][0]["title"] == "Real CDP Hotlist"

            # 3. Async same-origin fetch populating <pre> -> unwrapped cleanly
            async_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/async-render-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert async_res.status_code == 200
            assert json.loads(async_res.body.decode())["items"][0]["title"] == "Real CDP Hotlist"

            # 4. UTF-8 BOM RSS stripped and parsed cleanly
            bom_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/bom-rss.xml",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert parse_rss(bom_res.body).entries[0].title == "BOM RSS Entry"

            # 5. Cross-origin JS redirect to forbidden port is blocked and never reaches forbidden
            with pytest.raises(SourceFailure) as bad_js:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/js-redirect-forbidden",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert bad_js.value.code == "http_302"
            assert forbidden.requests == []

            # 6. Same-origin client redirect to oversize document is still blocked by max_bytes
            with pytest.raises(SourceFailure) as big_redir:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/client-redirect-oversize",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=128 * 1024,
                    ),
                    cfg,
                )
            assert big_redir.value.code == "response_too_large"

            # 7. Explicit 403 challenge is immediately classified as access_challenge + Retry-After
            with pytest.raises(SourceFailure) as chal:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/challenge-403",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert chal.value.code == "access_challenge"
            assert chal.value.http_status == 403
            assert chal.value.retry_after == 30

            assert eng._active == 0
            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets
        finally:
            await eng.aclose()
            await srv.stop()
            await forbidden.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_external_service_crash_and_recovery(monkeypatch):
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        srv = _LocalTestHttpServer()
        await cdp.start()
        port = cdp.port
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 5,
            "fetch_timeout": 15,
            "max_concurrency": 1,
        }
        req = FetchRequest(
            url=f"{srv.base_url}/rss.xml",
            expected_format="rss",
            website_id="nodeseek",
            accept="application/rss+xml",
        )
        try:
            # 1. Baseline fetch succeeds
            res1 = await eng.fetch(req, cfg)
            assert res1.status_code == 200
            assert eng._active == 0

            # 2. Abruptly kill external Chromium service -> cleanly classified as engine_unreachable
            cdp.kill()
            with pytest.raises(SourceFailure) as exc_down:
                await eng.fetch(req, cfg)
            assert exc_down.value.code == "engine_unreachable"
            assert eng._active == 0

            # 3. Restart fresh external Chromium on same port -> automatic recovery!
            cdp = _LocalChromiumCDP(binary, port=port)
            await cdp.start()
            res2 = await eng.fetch(req, cfg)
            assert res2.status_code == 200
            assert b"Real CDP RSS Entry" in res2.body
            assert eng._active == 0
        finally:
            await eng.aclose()
            await srv.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_full_browser_lifecycle_intermediate_non200_and_valid_data_first(monkeypatch):
    """Real Chromium CDP proves:
    1. Intermediate 403/cf-mitigated HTML page that navigates to 200 RSS completes and succeeds.
    2. Delayed JS navigation (> old 3s cap) completes within fetch_timeout and succeeds.
    3. Hanging 403/cf-mitigated challenge page respects fetch_timeout, returns access_challenge +
       Retry-After, and cleans up all browser targets and concurrency slots.
    4. HTTP 200 JSON whose content contains challenge keywords succeeds (valid-data-first).
    """
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        srv = _LocalTestHttpServer()
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Intermediate 403 + cf-mitigated HTML transitions via JS to 200 RSS -> SUCCESS
            res_inter = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/intermediate-403-to-rss",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert res_inter.status_code == 200
            parsed = parse_rss(res_inter.body)
            assert len(parsed.entries) == 1
            assert parsed.entries[0].title == "Real CDP RSS Entry"
            assert eng._active == 0

            # 2. Delayed JS navigation (3.6s > old 3s cap) completes within fetch_timeout -> SUCCESS
            res_slow = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/slow-js-redirect-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert res_slow.status_code == 200
            assert json.loads(res_slow.body)["items"][0]["title"] == "Real CDP Hotlist"
            assert eng._active == 0

            # 3. Genuine hanging 403/cf-mitigated challenge waits up to fetch_timeout, classifies
            #    access_challenge with Retry-After=45, and cleans up cleanly.
            started = time.monotonic()
            with pytest.raises(SourceFailure) as exc_hang:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/hanging-challenge-403",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    {**cfg, "fetch_timeout": 10},
                )
            elapsed = time.monotonic() - started
            assert exc_hang.value.code == "access_challenge"
            assert exc_hang.value.http_status == 403
            assert exc_hang.value.retry_after == 45
            assert 8.0 <= elapsed <= 14.0
            assert eng._active == 0

            # 4. Valid HTTP 200 JSON containing challenge text in a post title -> SUCCESS
            res_title = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/challenge-title-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert res_title.status_code == 200
            assert "cf-chl-opt" in json.loads(res_title.body)["items"][0]["title"]
            assert eng._active == 0

            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets
        finally:
            await eng.aclose()
            await srv.stop()
            cdp.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Real Chromium CDP test runs on Linux/WSL")
def test_real_cdp_http_307_redirects_and_sanitized_diagnostics(monkeypatch, caplog):
    """Real Chromium CDP regression suite for HTTP 307 temporary redirects & sanitized logs.

    Covers:
    1. Standard 307 Temporary Redirect (empty & text/plain, chained, same-URL + Set-Cookie)
       to normal RSS and JSON payloads.
    2. 307 -> HTML/challenge -> JS redirect -> (307 ->) RSS/JSON (monotonic response selection,
       never regressing to an earlier 307 response).
    3. HTML / external-script / POST-form navigation hitting an intermediate 307 before slow
       200 RSS/JSON (never aborting prematurely on the intermediate 307 hop).
    4. 307 -> 403 challenge classified accurately as access_challenge (not http_307).
    5. Terminal 307 without Location, 307 redirect loops (direct and after JS), and forbidden
       cross-port 307 redirects fail promptly with sanitized warning logs (zero query secrets).
    """
    binary = _require_chromium_binary()
    _ensure_playwright_node_driver_usable(monkeypatch)
    caplog.set_level(logging.WARNING, logger="seekbell.collectors.cloakbrowser_engine")

    async def scenario():
        cdp = _LocalChromiumCDP(binary)
        forbidden = _LocalTestHttpServer()
        await forbidden.start()
        srv = _LocalTestHttpServer(forbidden_port=forbidden.port)
        await cdp.start()
        await srv.start()
        eng = CloakBrowserEngine(allow_local_targets=True)
        cfg = {
            "cdp_url": cdp.cdp_url,
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 15,
            "max_concurrency": 1,
        }
        try:
            baseline_targets = len(await cdp.page_targets())

            # 1. Standard direct 307 redirects to RSS and JSON (empty, text/plain, chained, cookie)
            for path, expected_title in (
                ("/redirect-307-rss", "Redirected 307 RSS Entry"),
                ("/redirect-307-plain-rss", "Redirected 307 RSS Entry"),
                ("/redirect-307-chain-rss", "Redirected 307 RSS Entry"),
                ("/redirect-307-cookie-same", "Cookie 307 RSS Entry"),
            ):
                res = await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}{path}",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
                assert res.status_code == 200
                assert parse_rss(res.body).entries[0].title == expected_title

            json_res = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/redirect-307-json",
                    expected_format="json",
                    website_id="linuxdo",
                    accept="application/json",
                ),
                cfg,
            )
            assert json_res.status_code == 200
            assert json.loads(json_res.body)["items"][0]["title"] == "Redirected 307 Hotlist"

            # 2. 307 -> JS HTML -> RSS and 307 -> 403 challenge HTML -> JS -> 307 -> JSON
            res_307_js = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/redirect-307-to-js-rss",
                    expected_format="rss",
                    website_id="linuxdo",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert res_307_js.status_code == 200
            assert parse_rss(res_307_js.body).entries[0].title == "Redirected 307 RSS Entry"

            res_307_chal_307 = await eng.fetch(
                FetchRequest(
                    url=f"{srv.base_url}/redirect-307-to-403-to-307-json",
                    expected_format="json",
                    website_id="linuxdo",
                    accept="application/json",
                ),
                cfg,
            )
            assert res_307_chal_307.status_code == 200
            assert (
                json.loads(res_307_chal_307.body)["items"][0]["title"] == "Redirected 307 Hotlist"
            )

            # 3. Client nav (inline JS, external JS, POST form) -> intermediate 307 -> slow RSS
            for path in ("/js-then-307-rss", "/ext-js-then-307-rss", "/form-post-307-rss"):
                res_client = await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}{path}",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
                assert res_client.status_code == 200
                assert parse_rss(res_client.body).entries[0].title == "Redirected 307 RSS Entry"

            # 4. 307 -> 403 challenge must classify as access_challenge (NOT stale http_307)
            caplog.clear()
            with pytest.raises(SourceFailure) as chal_exc:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/redirect-307-to-challenge-403",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert chal_exc.value.code == "access_challenge"
            assert chal_exc.value.http_status == 403
            assert chal_exc.value.retry_after == 30
            assert any(
                "code=access_challenge" in rec.message
                and "status_trail=" in rec.message
                and "307" in rec.message
                and "stage=final_classification" in rec.message
                for rec in caplog.records
            )

            # 5. Terminal 307 without Location fails promptly as http_307 with diagnostic log
            caplog.clear()
            started_term = time.monotonic()
            with pytest.raises(SourceFailure) as term_exc:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/redirect-307-no-location",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert time.monotonic() - started_term < 5.0
            assert term_exc.value.code == "http_307"
            assert term_exc.value.http_status == 307
            assert any(
                "code=http_307" in rec.message
                and "location=-" in rec.message
                and "content_type=text/plain" in rec.message
                and "stage=final_classification" in rec.message
                for rec in caplog.records
            )

            # 6. Direct and client-nav 307 loops fail promptly without hanging and redact query
            for path, expected_stage in (
                ("/redirect-307-loop", "stage=goto_redirect_loop"),
                ("/js-then-307-loop", "stage=redirect_nav_failed"),
            ):
                caplog.clear()
                started_loop = time.monotonic()
                with pytest.raises(SourceFailure) as loop_exc:
                    await eng.fetch(
                        FetchRequest(
                            url=f"{srv.base_url}{path}",
                            expected_format="rss",
                            website_id="linuxdo",
                            accept="application/rss+xml",
                        ),
                        cfg,
                    )
                assert time.monotonic() - started_loop < 5.0
                assert loop_exc.value.code == "http_307"
                assert loop_exc.value.http_status == 307
                joined = "\n".join(rec.message for rec in caplog.records)
                assert expected_stage in joined
                assert "ERR_TOO_MANY_REDIRECTS" in joined
                assert "location=/redirect-307-loop?<redacted>" in joined
                assert "LOOP_SECRET" not in joined

            # 7. Cross-port 307 redirect is blocked before reaching forbidden port & logs redacted
            caplog.clear()
            with pytest.raises(SourceFailure) as forb_exc:
                await eng.fetch(
                    FetchRequest(
                        url=f"{srv.base_url}/redirect-307-forbidden",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert forb_exc.value.code == "http_302"
            assert forbidden.requests == []
            forb_logs = "\n".join(rec.message for rec in caplog.records)
            assert "code=http_302" in forb_logs
            assert "FORBIDDEN_SECRET" not in forb_logs
            assert "SECRET_RSS_TOKEN" not in forb_logs
            assert "SECRET_JSON_TOKEN" not in forb_logs

            assert eng._active == 0
            targets = await _wait_for_target_baseline(cdp, baseline_targets)
            assert len(targets) <= baseline_targets
        finally:
            await eng.aclose()
            await srv.stop()
            await forbidden.stop()
            cdp.stop()

    asyncio.run(scenario())
