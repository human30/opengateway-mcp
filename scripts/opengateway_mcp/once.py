"""Keeps a client from paying twice when it gives up on a slow call and asks again.

A paid request runs in its own thread to its end, whatever the client does. The same request
made while it runs waits for the same answer, and an answer nobody received is kept for the
next identical request. Nothing here knows about OpenGateway.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable

from .mcp_stdio import Call, ToolError

_KEEP_UNCLAIMED_S = 3600.0
_MAX_PARTS = 64


def fingerprint(*parts: Any) -> str:
    """A stable hash of plain values and bytes."""
    digest = hashlib.sha256()
    for part in parts:
        raw = part if isinstance(part, bytes) else json.dumps(part, sort_keys=True).encode()
        digest.update(str(len(raw)).encode() + b":" + raw)
    return digest.hexdigest()


class PaidParts:
    """Paid parts of a larger request, kept until every request that used one has succeeded.

    So a request that failed halfway doesn't buy its first half again. ``user`` names a request
    and stays the same when it is repeated. A part is dropped an hour after it was bought, and
    the oldest ones go first when there are too many.
    """

    def __init__(self, keep_s: float = _KEEP_UNCLAIMED_S, most: int = _MAX_PARTS) -> None:
        self._keep_s, self._most = keep_s, most
        self._parts: dict[str, tuple[float, Any, set[str]]] = {}  # The oldest is the first.
        self._lock = threading.Lock()

    def get(self, key: str, user: str) -> Any:
        """The part, or None."""
        with self._lock:
            self._expire()
            if key not in self._parts:
                return None
            _, value, users = self._parts[key]
            users.add(user)
            return value

    def put(self, key: str, user: str, value: Any) -> None:
        with self._lock:
            self._expire()
            _, _, users = self._parts.pop(key, (0.0, None, set()))
            self._parts[key] = (time.monotonic(), value, users | {user})
            while len(self._parts) > self._most:
                del self._parts[next(iter(self._parts))]

    def done(self, user: str) -> None:
        """``user`` has succeeded and needs its parts no longer."""
        with self._lock:
            self._expire()
            for key, (_, _, users) in list(self._parts.items()):
                if user in users:
                    users.remove(user)
                    if not users:
                        del self._parts[key]

    def _expire(self) -> None:
        now = time.monotonic()
        for key, (bought, _, _) in list(self._parts.items()):
            if now - bought > self._keep_s:
                del self._parts[key]


class _Entry:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.stop = threading.Event()
        self.result: Any = None
        self.error: Any = None
        self.finished_at = 0.0
        self.waiters = 0
        self.cancelled = False


class PaidCalls:
    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def busy(self) -> bool:
        """True while a paid result is in flight or kept for a retry."""
        with self._lock:
            return bool(self._entries)

    def run(
        self, key: str, work: Callable[[threading.Event], Any], call: Call
    ) -> tuple[Any, bool]:
        """Return ``(result, reused)``; raises ``Cancelled`` while the work goes on."""
        while True:
            now = time.monotonic()
            with self._lock:
                call.check()  # Preflight may have taken longer than the client was willing to wait.
                for old, entry in list(self._entries.items()):
                    if entry.done.is_set() and now - entry.finished_at > _KEEP_UNCLAIMED_S:
                        del self._entries[old]
                entry = self._entries.get(key)
                reused = entry is not None
                if entry is None:
                    entry = self._entries[key] = _Entry()
                    entry.waiters = 1
                    threading.Thread(
                        target=self._work, args=(key, entry, work), daemon=True
                    ).start()
                else:
                    entry.waiters += 1
                    entry.stop.clear()
            try:
                while not entry.done.wait(0.1):
                    call.check()
                call.check()
            except BaseException:
                with self._lock:
                    entry.waiters = max(0, entry.waiters - 1)
                    if entry.waiters == 0 and not entry.done.is_set():
                        entry.stop.set()
                raise
            with self._lock:
                entry.waiters = max(0, entry.waiters - 1)
                if self._entries.get(key) is entry:
                    del self._entries[key]
            if entry.cancelled:
                # Previous waiters abandoned this entry before sending; start fresh for this caller.
                continue
            if entry.error is not None:
                raise entry.error
            return entry.result, reused

    def has(self, key: str) -> bool:
        with self._lock:
            return key in self._entries

    def _work(self, key: str, entry: _Entry, work: Callable[[threading.Event], Any]) -> None:
        try:
            entry.result = work(entry.stop)
        except ToolError as exc:
            entry.error = exc
            entry.cancelled = bool(getattr(exc, "cancelled", False))
        except Exception as exc:
            entry.error = ToolError(f"Unexpected {type(exc).__name__}: {exc}")
        with self._lock:
            entry.finished_at = time.monotonic()
            if entry.cancelled and self._entries.get(key) is entry:
                del self._entries[key]
            entry.done.set()

    def drain(self, seconds: float) -> None:
        """Give running paid requests a moment to save their result before the process ends."""
        deadline = time.monotonic() + seconds
        with self._lock:
            entries = list(self._entries.values())
        for entry in entries:
            entry.done.wait(max(0.0, deadline - time.monotonic()))
