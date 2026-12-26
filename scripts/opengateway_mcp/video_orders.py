"""A durable video reservation, visible to all servers before the paid POST."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from typing import Any, Iterator, Optional

from .jobs import JobStore
from .mcp_stdio import ToolError

VIDEO_OVER = ("failed", "cancelled", "canceled", "expired")
SAME_VIDEO_S = 24 * 3600


class VideoOrders:
    def __init__(self, folder: str):
        self.folder = folder

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # Take the writer lock BEFORE checking for a duplicate. Never hold it over HTTP.
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            path = os.path.join(self.folder, "orders.sqlite3")
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            info = os.lstat(path)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
            ):
                raise OSError("orders store must be an owner-only regular file")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, created REAL, body TEXT)"
                )
                yield db
        except (OSError, sqlite3.Error) as exc:
            raise ToolError("Cannot access the local video orders. Check the data directory.") from exc

    @staticmethod
    def _write(db: sqlite3.Connection, job: dict[str, Any]) -> None:
        db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?)",
                   (job["id"], job["created"], json.dumps(job)))

    def reserve(self, about: dict[str, Any], new_take: bool) -> str:
        pending = "unconfirmed-" + uuid.uuid4().hex
        with self._transaction() as db:
            if not new_take:
                self._refuse_second_order(db, about["key"])
            self._write(db, dict(about, id=pending, created=time.time(), status="unconfirmed"))
            # Never prune a live duplicate guard just because 200 other orders arrived.
            db.execute("DELETE FROM jobs WHERE created < ? AND id NOT IN "
                       "(SELECT id FROM jobs ORDER BY created DESC LIMIT 200)",
                       (time.time() - SAME_VIDEO_S,))
        return pending

    def _refuse_second_order(self, db: sqlite3.Connection, key: str) -> None:
        for (body,) in db.execute("SELECT body FROM jobs WHERE created >= ? ORDER BY created DESC",
                                  (time.time() - SAME_VIDEO_S,)):
            job = json.loads(body)
            age = time.time() - float(job.get("created") or 0)
            if job.get("key") != key or job.get("status") in VIDEO_OVER:
                continue
            minutes = max(1, int(age // 60))
            if job["status"] == "unconfirmed":
                raise ToolError(
                    f"The same video was ordered {minutes} min ago and is not yet confirmed, "
                    "so it may have been billed. Tell the user; if they want it ordered "
                    "again, pass new_take=true."
                )
            raise ToolError(
                f"The same video was already ordered {minutes} min ago as job {job['id']}, so "
                "nothing was ordered now. Fetch it with opengateway_video_status, or pass "
                "new_take=true if the user wants a second, separately billed take."
            )

        # Pre-scope JSON files have no trustworthy owner. Never return their IDs or files.
        # Do not use recent(): it prunes old records, even if another server owns them.
        parent = os.path.dirname(self.folder)
        for name in os.listdir(parent):
            if not name.endswith(".json"):
                continue
            old = JobStore._read(os.path.join(parent, name))
            if (old and old.get("key") == key and old.get("status") not in VIDEO_OVER
                    and time.time() - float(old.get("created") or 0) <= SAME_VIDEO_S):
                raise ToolError(
                    "A matching legacy order may have been billed in the last day. Check the "
                    "original account before explicitly ordering again with new_take=true."
                )

    def remove(self, pending: str) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM jobs WHERE id = ?", (pending,))

    @staticmethod
    def _read(db: sqlite3.Connection, job_id: str) -> Optional[dict[str, Any]]:
        row = db.execute("SELECT body FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._transaction() as db:
            return self._read(db, job_id)

    def save(self, job_id: str, *, pending: str = "", **fields: Any) -> dict[str, Any]:
        with self._transaction() as db:
            job = self._read(db, pending or job_id) or {"created": time.time()}
            if pending:
                existing = self._read(db, job_id)
                if existing and existing.get("key") not in (None, job.get("key")):
                    raise ToolError("That job ID belongs to a different order.")
            job.update(fields, id=job_id)
            self._write(db, job)
            if pending:
                db.execute("DELETE FROM jobs WHERE id = ?", (pending,))
            return job

    def recent(self) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = db.execute("SELECT body FROM jobs ORDER BY created DESC LIMIT 10")
            return [json.loads(row[0]) for row in rows]
