"""Keeps the turns of chats on this computer, so that one can be carried on.

Every answer is a record of its own that names the one before it. A record never changes: the
earlier turns go out again exactly as before, which is what the models' caches need, a repeated
call stays the same request, and two questions after one answer don't get in each other's way.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import time
from typing import Any, Optional

KEPT_HOURS = 24


class Talks:
    def __init__(self, folder: str):
        self.folder = folder

    def _path(self, talk_id: str) -> str:
        return os.path.join(self.folder, f"{talk_id}.json")

    def read(self, talk_id: str) -> Optional[list[dict[str, Any]]]:
        """The turns up to ``talk_id``, oldest first, or None when any of them is gone."""
        self.forget_old()
        turns: list[dict[str, Any]] = []
        while talk_id:
            if not re.fullmatch(r"[0-9a-f]{16}", talk_id):
                return None
            try:
                with open(self._path(talk_id), encoding="utf-8") as handle:
                    turns.insert(0, json.load(handle))
                os.utime(self._path(talk_id))  # All of them live as long as the newest.
            except (OSError, ValueError):
                return None
            talk_id = turns[0]["after"]
        return turns or None

    def add(self, after: str, turn: dict[str, Any]) -> str:
        """Keep a turn, readable by this user only, and return the ID to carry on from."""
        self.forget_old()
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        talk_id = secrets.token_hex(8)
        fd, temporary = tempfile.mkstemp(dir=self.folder)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(turn, after=after), handle, ensure_ascii=False)
        os.replace(temporary, self._path(talk_id))
        return talk_id

    def forget_old(self) -> None:
        try:
            for name in os.listdir(self.folder):
                path = os.path.join(self.folder, name)
                if time.time() - os.stat(path).st_mtime > KEPT_HOURS * 3600:
                    os.unlink(path)
        except OSError:
            pass  # No folder yet, or another server was faster.
