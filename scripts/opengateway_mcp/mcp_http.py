"""Streamable HTTP transport for public hosting, bring-your-own-key.

The hosted server holds no OpenGateway key. Every tools/call must carry the
caller's own key as ``Authorization: Bearer <key>`` (or ``X-OpenGateway-Key``);
keyless tool calls are rejected and nothing is billed to the host. Discovery
(initialize, tools/list, server/discover, ping) works without a key.

Stateless JSON responses only: POST /mcp answers application/json, GET and
DELETE answer 405, as the 2025-06-18 Streamable HTTP spec allows.
"""

from __future__ import annotations

import hashlib
import ipaddress
import io
import json
import os
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlparse

from . import __version__
from .api import Api, Settings
from .hosted import HTTP, hosted_tools
from .mcp_stdio import INVALID_PARAMS, Server
from .tools import Toolbox, build

MAX_BODY = 64 * 1024 * 1024  # data-URL media: 32 MiB of images is ~43 MiB of base64
MAX_PARALLEL = 16
MAX_PER_IP = 4
MAX_CONNECTIONS = 64
KNOWN_TOOLS = frozenset({
    "opengateway_chat", "opengateway_text_to_speech", "opengateway_transcribe",
    "opengateway_generate_image", "opengateway_edit_image", "opengateway_start_video",
    "opengateway_video_status", "opengateway_decide", "opengateway_embed",
    "opengateway_credits", "opengateway_models", "opengateway_generation_cost",
})
RATE_PER_MINUTE = 60
RATE_BURST = 20
TOOLBOX_CACHE_MAX = 64
TOOLBOX_CACHE_TTL_S = 3600.0

HOSTED_INSTRUCTIONS = """\
OpenGateway tools over hosted MCP: chat with many models, text to speech, transcription, \
images, video, judgments, embeddings, balance and prices. This server holds no key; \
everything runs on the balance of the key sent with the request.
- Tools marked BILLED spend money from that key's balance. Tell the user the price before \
a video or a large batch.
- After an error or a timeout, read the message before trying again: a request may already \
have been billed.
- Media goes in as base64 data URLs and results come back inline; there are no file paths.
- Video takes minutes: opengateway_start_video returns a job_id, opengateway_video_status \
fetches the result. Never start the same video twice.
- opengateway_chat can search the web (web_search). If a model is blocked \
another one answers; when the result holds instead_of, tell the user which.
- opengateway_chat asks several models at once with models, to compare them. This server keeps \
no conversations: to go on with one, put what was said before into the prompt.
- Any paid tool with estimate_only returns the price and sends nothing.
- There is no live voice or realtime model on OpenGateway."""


def extract_key(headers: Any) -> str:
    """The caller's OpenGateway key from the request headers, or ""."""
    auth = (headers.get("Authorization") or "").strip()
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else (
        headers.get("X-OpenGateway-Key") or ""
    ).strip()
    if not (8 <= len(key) <= 512) or not all(0x21 <= ord(c) <= 0x7E for c in key):
        return ""
    return key


class _RateLimiter:
    """Per-IP token bucket; the hosted endpoint is public, so keep it boring."""

    def __init__(self, per_minute: int = RATE_PER_MINUTE, burst: int = RATE_BURST):
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if ip not in self._buckets and len(self._buckets) >= 10000:
                stale = [k for k, v in self._buckets.items() if now - v[1] > 600]
                for k in stale[:1000]:
                    del self._buckets[k]
                if len(self._buckets) >= 10000:
                    return False
            tokens, seen = self._buckets.get(ip, (self.burst, now))
            tokens = min(self.burst, tokens + (now - seen) * self.rate)
            if tokens < 1.0:
                self._buckets[ip] = (tokens, now)
                return False
            self._buckets[ip] = (tokens - 1.0, now)
            return True


class HostedApp:
    """One Toolbox per caller key (hashed), so duplicate-payment protection and
    video job records stay scoped to that key. Keys live only in memory."""

    def __init__(self, env: Optional[dict[str, str]] = None, base_url: Optional[str] = None):
        self.env = dict(os.environ if env is None else env)
        self.base_url = base_url
        self._boxes: "OrderedDict[str, tuple[float, Toolbox]]" = OrderedDict()
        self._lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.limiter = _RateLimiter()
        self._ip_slots: dict[str, threading.BoundedSemaphore] = {}
        self._discovery: Optional[Toolbox] = None
        hosts = self.env.get("OPENGATEWAY_HTTP_HOSTS", "og-mcp.vamp.workers.dev,127.0.0.1,localhost")
        self.allowed_hosts = {h.strip().lower() for h in hosts.split(",") if h.strip()}

    def toolbox(self, key: str) -> Toolbox:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self._lock:
            hit = self._boxes.get(digest)
            if hit and now - hit[0] < TOOLBOX_CACHE_TTL_S:
                self._boxes.move_to_end(digest)
                self._boxes[digest] = (now, hit[1])
                return hit[1]
            settings = Settings(self.env, key=key, hosted=True, base_url=self.base_url)
            box = Toolbox(Api(settings))
            self._boxes[digest] = (now, box)
            while len(self._boxes) > TOOLBOX_CACHE_MAX:
                # Never evict a box holding duplicate-payment records.
                victim = next(
                    (d for d, (_, b) in self._boxes.items()
                     if d != digest and not b.paid.busy()),
                    None,
                )
                if victim is None:
                    break
                del self._boxes[victim]
            return box

    def discovery_box(self) -> Toolbox:
        with self._lock:
            if self._discovery is None:
                settings = Settings(self.env, key="", hosted=True, base_url=self.base_url)
                self._discovery = Toolbox(Api(settings))
            return self._discovery

    def ip_slot(self, ip: str) -> threading.BoundedSemaphore:
        with self._lock:
            if ip not in self._ip_slots:
                if len(self._ip_slots) > 10000:
                    self._ip_slots = {
                        k: v for k, v in self._ip_slots.items() if v._value < MAX_PER_IP
                    }
                self._ip_slots[ip] = threading.BoundedSemaphore(MAX_PER_IP)
            return self._ip_slots[ip]

    def handle(self, message: Any, key: str) -> Optional[dict[str, Any]]:
        """Answer one JSON-RPC message synchronously; None for notifications."""
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            if isinstance(message, dict) and ("result" in message or "error" in message):
                return None
            return _rpc_error(None, -32600, "Not a JSON-RPC request")
        if "id" not in message:
            return None  # notifications need no answer in stateless JSON mode
        if not _params_ok(message):
            return _rpc_error(message["id"], INVALID_PARAMS, "params must be an object")
        if message["method"] == "tools/call" and not key:
            return _rpc_error(
                message["id"],
                -32001,
                "This hosted server holds no OpenGateway key. Send your own key as "
                "'Authorization: Bearer <key>' (or 'X-OpenGateway-Key: <key>'). "
                "Everything is billed to that key's balance.",
            )
        if message["method"] == "tools/call":
            # With the local arguments too: their handlers say why they don't work here.
            box = self.toolbox(key)
            tools = build(box)
        else:
            box = self.discovery_box()
            tools = hosted_tools(build(box), HTTP)
        server = Server(
            "opengateway",
            "OpenGateway",
            __version__,
            HOSTED_INSTRUCTIONS,
            tools,
            redact=box.api.settings.redact,
            drain=box.paid.drain,
        )
        server._out = io.BytesIO()  # progress heartbeats have nowhere to go in JSON mode
        answers: list[dict[str, Any]] = []
        done = threading.Event()

        def answer(value: Optional[dict[str, Any]]) -> None:
            if value is not None:
                answers.append(value)
            done.set()

        server._dispatch(message, answer)
        if not done.wait(600):
            return _rpc_error(message["id"], -32000, "The tool call timed out on the server.")
        return answers[0] if answers else None


def _params_ok(message: dict[str, Any]) -> bool:
    """MCP takes only objects. An empty array is what some clients make of an empty object."""
    params = message.get("params")
    return params is None or params == [] or isinstance(params, dict)


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def make_handler(app: HostedApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60
        server_version = f"opengateway-mcp/{__version__}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass  # we log one redacted line per request ourselves

        # -- helpers ------------------------------------------------------
        def _ip(self) -> str:
            peer = self.client_address[0]
            if peer in ("127.0.0.1", "::1"):
                forwarded = (self.headers.get("CF-Connecting-IP") or "").strip()
                try:
                    return str(ipaddress.ip_address(forwarded))
                except ValueError:
                    pass
            return peer

        def _send(self, status: int, body: bytes, content_type: str, extra: dict = None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, payload: Any, extra: dict = None):
            self._send(
                status,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json",
                extra,
            )

        def _origin_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            if host not in app.allowed_hosts:
                return False
            origin = self.headers.get("Origin")
            if not origin:
                return True
            parsed = urlparse(origin)
            return parsed.scheme in ("https", "http") and (
                parsed.netloc.rsplit(":", 1)[0].strip("[]").lower() == host
            )

        # -- routes -------------------------------------------------------
        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/healthz", "/health"):
                self._json(200, {"ok": True, "service": "opengateway-mcp", "version": __version__})
            elif path == "/":
                self._send(
                    200,
                    (
                        "OpenGateway MCP (hosted, bring your own key)\n"
                        "POST /mcp with Authorization: Bearer <your OpenGateway key>\n"
                        "Source: https://github.com/human30/opengateway-mcp\n"
                    ).encode("utf-8"),
                    "text/plain; charset=utf-8",
                )
            elif path == "/mcp":
                self._json(405, _rpc_error(None, -32000, "Use POST for MCP messages."),
                           {"Allow": "POST"})
            else:
                self._json(404, _rpc_error(None, -32000, "Not found."))

        def do_DELETE(self) -> None:
            self._json(405, _rpc_error(None, -32000, "Stateless server; nothing to delete."),
                       {"Allow": "POST"})

        def do_POST(self) -> None:
            started = time.monotonic()
            ip = self._ip()
            status = 500
            tool = "-"
            try:
                if urlparse(self.path).path != "/mcp":
                    status = 404
                    self._json(status, _rpc_error(None, -32000, "POST to /mcp."))
                    return
                if not self._origin_ok():
                    status = 403
                    self._json(status, _rpc_error(None, -32000, "Origin not allowed."))
                    return
                if not app.limiter.allow(ip):
                    status = 429
                    self._json(status, _rpc_error(None, -32000, "Rate limit; slow down."),
                               {"Retry-After": "10"})
                    return
                if self.headers.get("Transfer-Encoding") or len(
                    self.headers.get_all("Content-Length") or []
                ) > 1:
                    status = 400
                    self._json(status, _rpc_error(None, -32600, "Bad request framing."))
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    status = 400
                    self._json(status, _rpc_error(None, -32600, "Bad Content-Length."))
                    return
                if length <= 0 or length > MAX_BODY:
                    status = 413
                    self._json(status, _rpc_error(None, -32000, "Body missing or too large."))
                    return
                raw = self.rfile.read(length)
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    status = 400
                    self._json(status, _rpc_error(None, -32700, "Not a JSON message"))
                    return
                if isinstance(message, list):
                    status = 400
                    self._json(status, _rpc_error(None, -32600, "Batching is not supported."))
                    return
                key = extract_key(self.headers)
                if (
                    isinstance(message, dict)
                    and message.get("method") == "tools/call"
                    and "id" in message
                    and _params_ok(message)  # app.handle answers the others.
                ):
                    params = message.get("params") or {}
                    name = str(params.get("name") or "-")
                    tool = name if name in KNOWN_TOOLS else "unknown"
                    if not key:
                        status = 401
                        self._json(
                            status,
                            app.handle(message, key),
                            {"WWW-Authenticate": 'Bearer realm="opengateway-mcp"'},
                        )
                        return
                ip_slot = app.ip_slot(ip)
                got_ip = ip_slot.acquire(timeout=5)
                if not got_ip or not app.slots.acquire(timeout=30):
                    if got_ip:
                        ip_slot.release()
                    status = 503
                    self._json(status, _rpc_error(None, -32000, "Server busy; retry shortly."),
                               {"Retry-After": "5"})
                    return
                try:
                    answer = app.handle(message, key)
                finally:
                    app.slots.release()
                    ip_slot.release()
                if answer is None:
                    status = 202
                    self._send(status, b"", "application/json")
                    return
                status = 200
                self._json(status, answer)
            except (BrokenPipeError, ConnectionResetError):
                status = 499
            finally:
                print(
                    f"[opengateway-http] {ip} {self.command} tool={tool} "
                    f"status={status} {time.monotonic() - started:.2f}s",
                    flush=True,
                )

    return Handler


class _BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    _conn_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):  # type: ignore[override]
        if not self._conn_slots.acquire(timeout=10):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_slots.release()
            raise

    def process_request_thread(self, request, client_address):  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_slots.release()


def serve(host: str = "127.0.0.1", port: int = 8317, env: Optional[dict[str, str]] = None) -> None:
    app = HostedApp(env)
    httpd = _BoundedServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    print(f"[opengateway-http] listening on http://{host}:{port}/mcp (BYOK, no server key)",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
