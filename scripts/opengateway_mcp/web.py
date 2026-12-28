"""HTTP for paid APIs, on the standard library.

The one rule here: a request that may have cost money is never sent a second time on its
own. ``send`` therefore tells apart "it never left", "it was turned away before it started"
and "no answer came, so it may have been billed". Nothing here knows about OpenGateway.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any, BinaryIO, Callable, Optional
from urllib.parse import urlparse

from .mcp_stdio import ToolError

REDIRECTS = frozenset({301, 302, 303, 307, 308})
_CHUNK = 256 * 1024
_PROXY_APPS = ipaddress.ip_network("198.18.0.0/15")


class NotSent(Exception):
    """The request never reached the server."""


class NoAnswer(Exception):
    """The request was sent, but the connection ended before a full answer came."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Following one would hand the Authorization header to another host.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    system = "/etc/ssl/cert.pem"
    if not (paths.cafile or paths.capath) and os.path.isfile(system):
        context.load_verify_locations(system)  # python.org builds for macOS ship no list.
    return context


_opener: Optional[urllib.request.OpenerDirector] = None


def _open(request: urllib.request.Request, timeout: float) -> Any:
    global _opener
    if _opener is None:
        # Explicit handlers only: no proxy from the environment, no file/ftp/data.
        opener = urllib.request.OpenerDirector()
        for handler in (
            urllib.request.UnknownHandler(),
            urllib.request.HTTPHandler(),
            urllib.request.HTTPSHandler(context=_tls()),
            urllib.request.HTTPDefaultErrorHandler(),
            _NoRedirect(),
            urllib.request.HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        _opener = opener  # Only now, because another thread may already be waiting for it.
    return _opener.open(request, timeout=timeout)


class Reply:
    """An open HTTP answer. Use it as a context manager."""

    def __init__(self, raw: Any):
        self._raw = raw
        self.status: int = raw.getcode()
        self.headers = raw.headers

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._raw.close()

    @property
    def content_type(self) -> str:
        return str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()

    def chunks(self, max_bytes: int) -> Iterator[bytes]:
        total = 0
        while True:
            try:
                chunk = self._raw.read(_CHUNK)
            except (OSError, http.client.HTTPException) as exc:
                raise NoAnswer(type(exc).__name__) from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ToolError(f"The answer is larger than {max_bytes // 1048576} MiB.")
            yield chunk
        # http.client reports a short body as a plain end when it is read in chunks.
        expected = str(self.headers.get("Content-Length") or "")
        if expected.isdigit() and total < int(expected):
            raise NoAnswer("the answer was cut short")

    def read(self, max_bytes: int = 256 * 1024 * 1024) -> bytes:
        return b"".join(self.chunks(max_bytes))

    def json(self, max_bytes: int = 256 * 1024 * 1024) -> Any:
        try:
            return json.loads(self.read(max_bytes).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise NoAnswer("the answer was not JSON") from None

    def lines(self) -> Iterator[str]:
        """Lines of a server-sent event stream."""
        while True:
            try:
                line = self._raw.readline()
            except (OSError, http.client.HTTPException) as exc:
                raise NoAnswer(type(exc).__name__) from exc
            if not line:
                return
            yield line.decode("utf-8", "replace").rstrip("\r\n")


def send(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: Optional[bytes] = None,
    timeout: float,
) -> Reply:
    """Send once, follow nothing, and return the answer whatever its status."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        return Reply(_open(request, timeout))
    except urllib.error.HTTPError as exc:
        return Reply(exc)
    except urllib.error.URLError as exc:
        # urllib also wraps errors during writes: a partial send cannot be ruled out.
        preflight = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)
        if isinstance(exc.reason, preflight):
            raise NotSent(_reason(exc.reason)) from exc
        raise NoAnswer(_reason(exc.reason)) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise NoAnswer(_reason(exc)) from exc


def _reason(exc: Any) -> str:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"certificate check failed: {exc.verify_message}"
    if isinstance(exc, socket.gaierror):
        return "the host name could not be found"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timed out"
    return str(getattr(exc, "strerror", None) or exc or type(exc).__name__)


def multipart(
    fields: dict[str, Any], files: list[tuple[str, str, bytes, str]]
) -> tuple[bytes, str]:
    """Build a form body from ``fields`` and ``(field, file name, bytes, type)`` files."""
    boundary = secrets.token_hex(24)
    parts: list[bytes] = []
    for name, value in fields.items():
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        parts.append(head.encode("utf-8"))
    for field, filename, raw, mime in files:
        safe = re.sub(r'[\x00-\x1f"\\]', "_", filename).encode("utf-8", "replace")
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="'
        parts += [head.encode("utf-8"), safe, f'"\r\nContent-Type: {mime}\r\n\r\n'.encode()]
        parts += [raw, b"\r\n"]
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def is_local(host: Optional[str]) -> bool:
    return (host or "").lower() in ("localhost", "127.0.0.1", "::1")


def download(
    url: str,
    write: Callable[[], tuple[BinaryIO, str]],
    *,
    trusted_origin: str,
    timeout: float,
    max_bytes: int,
    hops: int = 3,
) -> str:
    """Fetch a result the API pointed to, without credentials, into the file ``write`` opens."""
    for _ in range(hops + 1):
        _check_public(url, trusted_origin)
        with send("GET", url, headers={"Accept": "*/*"}, timeout=timeout) as reply:
            if reply.status in REDIRECTS and reply.headers.get("Location"):
                url = urllib.parse.urljoin(url, reply.headers["Location"])
                continue
            if reply.status != 200:
                raise NoAnswer(f"the file server answered HTTP {reply.status}")
            return save_stream(reply, write, max_bytes)
    raise NoAnswer("too many redirects")


def save_stream(reply: Reply, write: Callable[[], tuple[BinaryIO, str]], max_bytes: int) -> str:
    """Write an answer to disk and remove the file again when it arrives broken."""
    handle, path = write()
    try:
        with handle:
            for chunk in reply.chunks(max_bytes):
                handle.write(chunk)
            empty = handle.tell() == 0
        if empty:
            raise NoAnswer("the file was empty")
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _check_public(url: str, trusted_origin: str) -> None:
    parsed, trusted = urlparse(url), urlparse(trusted_origin)
    if (parsed.scheme, parsed.netloc) == (trusted.scheme, trusted.netloc):
        return
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not host:
        raise ToolError("The result points to an address that is not https, so it was not opened.")
    try:
        found = {str(info[4][0]) for info in socket.getaddrinfo(host, None)}
    except OSError:
        raise NoAnswer("the file server's name could not be found") from None
    if not all(_is_public(ip) for ip in found):
        raise ToolError("The result points into a private network, so it was not opened.")
    if parsed.port not in (None, 443):
        raise ToolError("The result points to an address that is not https, so it was not opened.")


def _is_public(ip: str) -> bool:
    address = ipaddress.ip_address(ip.split("%")[0])
    # Local proxy apps such as Clash and Surge answer every name from this test range.
    return address.is_global or address in _PROXY_APPS
