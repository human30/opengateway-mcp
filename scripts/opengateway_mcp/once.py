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


def fingerprint(*parts: Any) -> str:
    """A stable hash of plain values and bytes."""
    digest = hashlib.sha256()
    for part in parts:
        raw = part if isinstance(part, bytes) else json.dumps(part, sort_keys=True).encode()
        digest.update(str(len(raw)).encode() + b":" + raw)
    return digest.hexdigest()


class _Entry:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: Any = None
        self.finished_at = 0.0


class PaidCalls:
    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def run(self, key: str, work: Callable[[], Any], call: Call) -> tuple[Any, bool]:
        """Return ``(result, reused)``; raises ``Cancelled`` while the work goes on."""
        now = time.monotonic()
        with self._lock:
            for old, entry in list(self._entries.items()):
                if entry.done.is_set() and now - entry.finished_at > _KEEP_UNCLAIMED_S:
                    del self._entries[old]
            entry = self._entries.get(key)
            reused = entry is not None
            if entry is None:
                entry = self._entries[key] = _Entry()
                threading.Thread(target=self._work, args=(entry, work), daemon=True).start()
        while not entry.done.wait(0.1):
            call.check()
        call.check()
        with self._lock:
            if self._entries.get(key) is entry:
                del self._entries[key]
        if entry.error is not None:
            raise entry.error
        return entry.result, reused

    def has(self, key: str) -> bool:
        with self._lock:
            return key in self._entries

    @staticmethod
    def _work(entry: _Entry, work: Callable[[], Any]) -> None:
        try:
            entry.result = work()
        except ToolError as exc:
            entry.error = exc
        except Exception as exc:
            entry.error = ToolError(f"Unexpected {type(exc).__name__}: {exc}")
        entry.finished_at = time.monotonic()
        entry.done.set()

    def drain(self, seconds: float) -> None:
        """Give running paid requests a moment to save their result before the process ends."""
        deadline = time.monotonic() + seconds
        with self._lock:
            entries = list(self._entries.values())
        for entry in entries:
            entry.done.wait(max(0.0, deadline - time.monotonic()))
