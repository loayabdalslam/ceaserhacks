from __future__ import annotations

import json
import secrets
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

from .server import MCPServer

MAX_BODY = 1 << 20  # 1 MiB
MCP_PATH = "/mcp"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def make_http_server(server: MCPServer, host: str, port: int, token: str,
                     *, path: str = MCP_PATH,
                     err: TextIO | None = None) -> ThreadingHTTPServer:
    """Build a stateless MCP Streamable-HTTP style endpoint.

    POST <path> with a JSON-RPC message returns a JSON-RPC response, or 202 for
    notifications. Requests must carry a bearer token. The handler serializes
    MCP calls because the vault and ledger are not thread-safe.
    """
    if not token:
        raise ValueError("an HTTP token is required")
    log = err or sys.stderr
    call_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "CaesarHacks/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[caesarhacks] http {self.address_string()} {fmt % args}", file=log)

        # ------------------------------------------------------------ helpers
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _error(self, code: int, message: str) -> None:
            self._send(code, _json_bytes({"error": message}), "application/json")

        def _host_ok(self) -> bool:
            header = (self.headers.get("Host") or "").strip().lower()
            if not header:
                return False
            if header.startswith("["):  # [::1]:port
                name = header[1:].split("]", 1)[0]
            else:
                name = header.rsplit(":", 1)[0] if header.count(":") == 1 else header
            return name in _LOOPBACK_HOSTS or name == host.lower()

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            try:
                from urllib.parse import urlparse
                name = (urlparse(origin).hostname or "").lower()
            except ValueError:
                return False
            return name in _LOOPBACK_HOSTS or name == host.lower()

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization") or ""
            if header.lower().startswith("bearer "):
                candidate = header[7:].strip()
            else:
                candidate = (self.headers.get("X-CaesarHacks-Token") or "").strip()
            return bool(candidate) and secrets.compare_digest(candidate, token)

        # ------------------------------------------------------------- routes
        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._error(403, "forbidden host")
                return
            if self.path.rstrip("/") == "/health":
                self._send(200, _json_bytes({"status": "ok", "server": "caesarhacks"}),
                           "application/json")
                return
            if self.path.split("?", 1)[0] == path:
                self._error(405, "use POST for MCP messages")
                return
            self._error(404, "not found")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Allow", "POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._error(403, "forbidden host")
                return
            if not self._origin_ok():
                self._error(403, "forbidden origin")
                return
            if not self._authorized():
                self._error(401, "missing or invalid bearer token")
                return
            if self.path.split("?", 1)[0] != path:
                self._error(404, "not found")
                return
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                self._error(411, "Content-Length required")
                return
            if length <= 0 or length > MAX_BODY:
                self._error(413, "request body missing or too large")
                return
            raw = self.rfile.read(length)
            try:
                message = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(400, _json_bytes({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }), "application/json")
                return
            with call_lock:
                payload = server.handle_message(message)
            if payload is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, _json_bytes(payload), "application/json")

    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        raise OSError(f"could not bind {host}:{port}: {exc}") from exc
    httpd.daemon_threads = True
    return httpd


def serve_http(server: MCPServer, host: str, port: int, token: str,
               *, path: str = MCP_PATH, err: TextIO | None = None) -> None:
    log = err or sys.stderr
    httpd = make_http_server(server, host, port, token, path=path, err=log)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
        print("[caesarhacks] http transport closed", file=log)


def default_token(state_dir, explicit: str | None = None) -> str:
    """Return the operator token, persisting a generated one in state/."""
    import os
    from pathlib import Path

    if explicit:
        return explicit
    env = os.environ.get("CAESARHACKS_TOKEN")
    if env:
        return env
    path = Path(state_dir) / "http_token"
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def parse_listen(value: str) -> tuple[str, int]:
    """Parse 'host:port' with IPv4/hostname or [::1]:port."""
    text = (value or "").strip()
    if not text:
        raise ValueError("listen address is empty")
    if text.startswith("["):
        name, _, rest = text[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError("listen address must be [ipv6]:port")
        port_text = rest[1:]
    else:
        if text.count(":") != 1:
            raise ValueError("listen address must be host:port")
        name, port_text = text.rsplit(":", 1)
    if not name:
        raise ValueError("listen host is empty")
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(f"invalid port: {port_text!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range: {port}")
    return name, port


def is_loopback(name: str) -> bool:
    if name.lower() in _LOOPBACK_HOSTS:
        return True
    try:
        return socket.gethostbyname(name).startswith("127.")
    except OSError:
        return False
