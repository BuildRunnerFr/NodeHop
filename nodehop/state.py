"""Who owns each project right now, plus a lock so two handoffs never overlap."""

from __future__ import annotations

import contextlib
import fcntl
import json
import time
from pathlib import Path
from typing import Iterator, Optional

from nodehop.config import home_dir


class State:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or home_dir() / "state.json"
        self.data = {"projects": {}}
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
            self.data.setdefault("projects", {})

    def get(self, project: str) -> dict:
        return self.data["projects"].get(project, {})

    def owner(self, project: str, default: str) -> str:
        return self.get(project).get("owner", default)

    def update(self, project: str, **fields) -> None:
        entry = self.data["projects"].setdefault(project, {})
        entry.update({k: v for k, v in fields.items()})
        entry["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n")
        tmp.replace(self.path)


@contextlib.contextmanager
def locked(timeout: float = 120.0) -> Iterator[None]:
    """Process-wide lock: a sleep handoff and a watcher handback must not race."""
    lock_path = home_dir() / "lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("another NodeHop operation is still running")
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
