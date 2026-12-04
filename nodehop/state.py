"""Who owns each project right now, plus a lock so two handoffs never overlap."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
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

    def reload(self) -> None:
        """Re-read the file: a long-running watcher must see what other commands wrote."""
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
            self.data.setdefault("projects", {})

    def peer(self, name: str) -> dict:
        return self.data.setdefault("peers", {}).get(name, {})

    def update_peer(self, name: str, **fields) -> None:
        with self._fresh():
            self.data.setdefault("peers", {}).setdefault(name, {}).update(fields)

    def local(self) -> dict:
        """This machine's own bookkeeping (last copy time, …)."""
        return self.data.setdefault("local", {})

    def update_local(self, **fields) -> None:
        with self._fresh():
            self.local().update(fields)

    def get(self, project: str) -> dict:
        return self.data["projects"].get(project, {})

    def owner(self, project: str, default: str) -> str:
        return self.get(project).get("owner", default)

    def update(self, project: str, **fields) -> None:
        with self._fresh():
            entry = self.data["projects"].setdefault(project, {})
            entry.update({k: v for k, v in fields.items()})
            entry["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    @contextlib.contextmanager
    def _fresh(self) -> Iterator[None]:
        """Read-modify-write under a file lock: several NodeHop processes (sync, on-wake,
        commands over SSH) write this file; each must change only its own fields."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                self.reload()
                yield
                self.save()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n")
        tmp.replace(self.path)


@contextlib.contextmanager
def locked(timeout: float = 120.0, role: str = "work", preempt: bool = False) -> Iterator[None]:
    """Process-wide lock: a sleep handoff and a watcher handback must not race.

    A routine pre-sync holds it with role "sync"; `preempt=True` (going to sleep)
    stops such a sync instead of waiting for its copy to finish.
    """
    lock_path = home_dir() / "lock"
    owner_path = home_dir() / "lock.owner"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as fh:
        deadline = time.monotonic() + timeout
        preempted = False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if preempt and not preempted:
                    preempted = _stop_sync_holder(owner_path)
                if time.monotonic() > deadline:
                    raise TimeoutError("another NodeHop operation is still running") from None
                time.sleep(0.2)
        try:
            owner_path.write_text(f"{os.getpid()} {role}\n")
        except OSError:
            pass
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _stop_sync_holder(owner_path: Path) -> bool:
    try:
        pid, role = owner_path.read_text().split()[:2]
        if role == "sync" and int(pid) != os.getpid():
            os.kill(int(pid), signal.SIGTERM)
            return True
    except (OSError, ValueError):
        pass
    return False
