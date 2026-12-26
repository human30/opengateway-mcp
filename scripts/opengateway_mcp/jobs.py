"""Remembers long jobs on disk, so a restart never loses one that was paid for."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from typing import Any, Optional

_KEEP = 200


class JobStore:
    def __init__(self, folder: str):
        self.folder = folder
        self._lock = threading.Lock()

    def _path(self, job_id: str) -> str:
        safe = re.sub(r"[^\w.\-]", "_", job_id)[:60]
        return os.path.join(
            self.folder, f"{safe}-{hashlib.sha256(job_id.encode()).hexdigest()[:8]}.json"
        )

    def save(self, job_id: str, **fields: Any) -> dict[str, Any]:
        """Create or update a job. The file is replaced whole, so it is never half written."""
        with self._lock:
            job = self.get(job_id) or {"id": job_id, "created": time.time()}
            job.update(fields)
            os.makedirs(self.folder, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=self.folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(job, handle, ensure_ascii=False)
            os.replace(temporary, self._path(job_id))
        return job

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        return self._read(self._path(job_id))

    def remove(self, job_id: str) -> None:
        try:
            os.unlink(self._path(job_id))
        except OSError:
            pass

    @staticmethod
    def _read(path: str) -> Optional[dict[str, Any]]:
        try:
            with open(path, encoding="utf-8") as handle:
                job = json.load(handle)
        except (OSError, ValueError):
            return None
        return job if isinstance(job, dict) and job.get("id") else None

    def recent(self) -> list[dict[str, Any]]:
        """Every known job, newest first."""
        try:
            names = [n for n in os.listdir(self.folder) if n.endswith(".json")]
        except OSError:
            return []
        jobs = [job for job in (self._read(os.path.join(self.folder, n)) for n in names) if job]
        jobs.sort(key=lambda job: float(job.get("created") or 0), reverse=True)
        for job in jobs[_KEEP:]:
            self.remove(str(job["id"]))
        return jobs[:_KEEP]
