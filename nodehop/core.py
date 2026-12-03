"""The relay itself: handoff, receive, hand back, pre-sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from nodehop.config import Config, Peer, Project
from nodehop.modules import get_module
from nodehop.modules.base import Module
from nodehop.runner import Runner
from nodehop.state import State, locked
from nodehop.transport import SSHTransport

TransportFactory = Callable[[Peer, Runner, List[str]], SSHTransport]


class NodeHop:
    def __init__(
        self,
        config: Config,
        runner: Runner,
        state: Optional[State] = None,
        transport_factory: TransportFactory = SSHTransport,
    ):
        self.config = config
        self.runner = runner
        self.state = state or State()
        self.transport_factory = transport_factory

    # ---- helpers ------------------------------------------------------------
    @property
    def me(self) -> str:
        return self.config.machine

    def module(self, project: Project) -> Module:
        return get_module(project.module)(self.config, self.runner)

    def transport(self, machine: str) -> SSHTransport:
        return self.transport_factory(self.config.peer(machine), self.runner, self.config.extra_path)

    def owner(self, name: str) -> str:
        return self.state.owner(name, default=self.config.primary)

    def _record(self, name: str, **fields) -> None:
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would record {name}: {fields}")
            return
        self.state.update(name, **fields)

    def owned_here(self) -> List[str]:
        return [name for name in self.config.projects if self.owner(name) == self.me]

    # ---- local agent control -----------------------------------------------
    def start(self, name: str, resume: bool = False) -> None:
        project = self.config.project(name)
        owner = self.owner(name)
        if owner != self.me:
            raise RuntimeError(f"{name} is owned by {owner}: run `nodehop pull {name}` to take it back first")
        module = self.module(project)
        meta = module.snapshot(project) if resume else {}
        module.start(project, meta, resume=resume)

    def stop(self, name: str) -> bool:
        project = self.config.project(name)
        return self.module(project).stop(project)

    # ---- handoff (sender side) ----------------------------------------------
    def handoff(self, names: Iterable[str], target: str, reason: str = "manual", force: bool = False) -> List[str]:
        """Stop each project here, copy it to `target`, and resume it there."""
        if target == self.me:
            raise ValueError("cannot hand off to this machine itself")
        done = []
        with locked():
            transport = self.transport(target)
            for name in names:
                project = self.config.project(name)
                if self.owner(name) != self.me and not force:
                    self.runner.log(f"{name}: skipped, owned by {self.owner(name)}")
                    continue
                if self._handoff_one(project, transport, target, reason):
                    done.append(name)
        return done

    def _handoff_one(self, project: Project, transport: SSHTransport, target: str, reason: str) -> bool:
        module = self.module(project)
        self.runner.log(f"{project.name}: handoff to {target} ({reason})")
        was_running = module.stop(project)
        meta = module.snapshot(project)
        meta.update({"was_running": was_running, "reason": reason})
        try:
            self._push(project, module, meta, transport)
            transport.nodehop("receive", project.name, "--from", self.me, "--meta", json.dumps(meta))
        except Exception as exc:  # leave the work where it was rather than lose it
            self.runner.log(f"{project.name}: handoff to {target} failed: {exc}")
            if was_running and reason != "sleep":
                module.start(project, meta, resume=True)
            return False
        self._record(project.name, owner=target, origin=self.me, session_id=meta.get("session_id"))
        self.runner.log(f"{project.name}: now running on {target}")
        return True

    def _push(self, project: Project, module: Module, meta: dict, transport: SSHTransport) -> None:
        transport.push_dir(Path(project.path), project.path, delete=True, excludes=self.config.excludes)
        for local, remote in module.extra_transfers(project, meta):
            transport.push_dir(local, remote, delete=False)

    # ---- receive (target side, called over SSH) -----------------------------
    def receive(self, name: str, origin: str, meta: Dict) -> None:
        project = self.config.project(name)
        module = self.module(project)
        with locked():
            module.stop(project)  # never leave a stale copy running next to the new one
            self._record(name, owner=self.me, origin=origin, session_id=meta.get("session_id"))
            if meta.get("was_running"):
                module.start(project, meta, resume=True)
        self.runner.log(f"{name}: received from {origin}")

    # ---- pull: ask the current owner to send a project here ------------------
    def pull(self, name: str) -> None:
        owner = self.owner(name)
        if owner == self.me:
            self.runner.log(f"{name}: already here")
            return
        self.transport(owner).nodehop("handoff", name, "--to", self.me, "--reason", "pull", timeout=1800)

    # ---- pre-sync: keep the target warm so the sleep handoff is fast -----------
    def sync(self, target: str) -> None:
        transport = self.transport(target)
        if not transport.is_up():
            self.runner.log(f"sync: {target} unreachable, skipped")
            return
        with locked():
            for name in self.owned_here():
                project = self.config.project(name)
                module = self.module(project)
                meta = module.snapshot(project)
                self._push(project, module, meta, transport)

    # ---- lid events ------------------------------------------------------------
    def on_sleep(self, target: Optional[str] = None) -> List[str]:
        names = self.owned_here()
        if not names or self.me != self.config.primary:
            return []
        return self.handoff(names, self.config.target(target), reason="sleep")

    def on_wake(self) -> None:
        """Kill local agents for projects that now live elsewhere (stale copies)."""
        for name, project in self.config.projects.items():
            if self.owner(name) != self.me:
                self.module(project).stop(project)

    # ---- watcher: hand work back as soon as its origin is awake ------------------
    def watch_tick(self, streaks: Dict[str, int]) -> List[str]:
        returned: List[str] = []
        by_origin: Dict[str, List[str]] = {}
        for name in self.owned_here():
            origin = self.state.get(name).get("origin")
            if origin and origin != self.me and origin in self.config.peers:
                by_origin.setdefault(origin, []).append(name)
        for origin, names in by_origin.items():
            if self.transport(origin).is_up():
                streaks[origin] = streaks.get(origin, 0) + 1
            else:
                streaks[origin] = 0
                continue
            if streaks[origin] >= self.config.confirm_polls:
                self.runner.log(f"watch: {origin} is back, handing back {', '.join(names)}")
                returned += self.handoff(names, origin, reason="return")
                streaks[origin] = 0
        return returned

    def watch(self, once: bool = False) -> None:
        streaks: Dict[str, int] = {}
        self.runner.log(f"watch: started on {self.me}, polling every {self.config.poll_seconds}s")
        while True:
            try:
                self.watch_tick(streaks)
            except Exception as exc:
                self.runner.log(f"watch: error: {exc}")
            if once:
                return
            self.runner.sleep(self.config.poll_seconds)

    # ---- status -------------------------------------------------------------------
    def status(self) -> List[dict]:
        rows = []
        for name, project in self.config.projects.items():
            entry = self.state.get(name)
            owner = self.owner(name)
            rows.append(
                {
                    "project": name,
                    "owner": owner,
                    "running_here": owner == self.me and self.module(project).is_running(project),
                    "session_id": entry.get("session_id"),
                    "updated": entry.get("updated"),
                }
            )
        return rows
