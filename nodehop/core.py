"""The relay itself: handoff, receive, hand back, pre-sync."""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from nodehop import gui
from nodehop.config import Config, Project, check_project_name, home_dir
from nodehop.modules import get_module
from nodehop.modules.base import Module
from nodehop.runner import CommandError, Runner
from nodehop.state import State, locked
from nodehop.transport import SSHTransport

TransportFactory = Callable[..., SSHTransport]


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
        return self.transport_factory(
            self.config.peer(machine), self.runner, self.config.extra_path, ssh_key=self.config.ssh_key_path()
        )

    def owner(self, name: str) -> str:
        return self.state.owner(name, default=self.config.primary)

    def _record(self, name: str, **fields) -> None:
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would record {name}: {fields}")
            return
        self.state.update(name, **fields)

    @staticmethod
    def inbox(name: str) -> Path:
        return home_dir() / "inbox" / name

    def owned_here(self) -> List[str]:
        return [name for name in self.config.projects if self.owner(name) == self.me]

    def in_conflict(self, name: str) -> bool:
        return bool(self.state.get(name).get("conflict"))

    def active_here(self) -> List[str]:
        """Projects NodeHop protects right now: owned here, switched on, no pending conflict."""
        return [
            name for name in self.owned_here()
            if self.config.projects[name].active and not self.in_conflict(name)
        ]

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
    def handoff(self, names: Iterable[str], target: str, reason: str = "manual", force: bool = False,
                deadline: Optional[float] = None) -> List[str]:
        """Stop each project here, copy it to `target`, and resume it there.

        `deadline` (time.monotonic()) bounds the copies: going to sleep, a
        transfer that would not finish in time is cut short and the target
        resumes from the last complete pre-sync copy it already has.
        """
        if target == self.me:
            raise ValueError("cannot hand off to this machine itself")
        done = []
        with locked(preempt=reason == "sleep"):
            transport = self.transport(target)
            for name in names:
                project = self.config.project(name)
                if self.owner(name) != self.me and not force:
                    self.runner.log(f"{name}: skipped, owned by {self.owner(name)}")
                    continue
                if self._handoff_one(project, transport, target, reason, deadline):
                    done.append(name)
        return done

    def _handoff_one(self, project: Project, transport: SSHTransport, target: str, reason: str,
                     deadline: Optional[float] = None) -> bool:
        module = self.module(project)
        self.runner.log(f"{project.name}: handoff to {target} ({reason})")
        was_busy = module.is_running(project) and module.is_busy(project)
        was_running = module.stop(project)
        meta = module.snapshot(project)
        meta.update({"was_running": was_running, "was_busy": was_busy, "reason": reason})
        if was_running:
            self.runner.log(f"{project.name}: agent was {'working' if was_busy else 'idle'}")
        asked = False
        try:
            self._push(project, module, meta, transport, deadline)
            asked = True
            transport.nodehop("receive", project.name, "--from", self.me, "--meta", json.dumps(meta))
            if self.runner.dry_run:
                self.runner.log(f"{project.name}: [dry-run] would now run on {target}")
                return True
        except Exception as exc:  # leave the work where it was rather than lose it
            self.runner.log(f"{project.name}: handoff to {target} failed: {exc}")
            if asked and self._no_answer(exc) and self._took_it(project, transport, target):
                # Only the answer got lost: restarting here, or sending the work again,
                # would put a second agent next to the one already running over there.
                self._record(project.name, owner=target, origin=self.me, reason=reason,
                             session_id=meta.get("session_id"), paused_for_sleep=False)
                self.runner.log(f"{project.name}: {target} did receive it, now running there")
                return True
            if reason == "sleep" and self._resume_from_last_copy(project, transport, target, meta):
                return True
            if was_running and reason != "sleep":
                module.start(project, meta, resume=True)
            elif was_running:
                self._record(project.name, paused_for_sleep=True)  # restarted here on wake-up
            return False
        self._record(project.name, owner=target, origin=self.me, reason=reason,
                     session_id=meta.get("session_id"), paused_for_sleep=False)
        self.runner.log(f"{project.name}: now running on {target}")
        return True

    @staticmethod
    def _no_answer(exc: Exception) -> bool:
        """The connection dropped or timed out (ssh: 255, our timeout: 124), as opposed to the
        other machine answering that it could not do it."""
        return isinstance(exc, CommandError) and exc.result.returncode in (124, 255)

    def _took_it(self, project: Project, transport: SSHTransport, target: str) -> bool:
        """After a `receive` that failed from here: did the target become the owner all the same?"""
        if self.runner.dry_run:
            return False
        try:
            where = transport.prepare(project.name, project.module, project.path, str(Path.home()), timeout=15)
        except Exception:
            return False
        return where.get("owner") == target

    def _resume_from_last_copy(self, project: Project, transport: SSHTransport, target: str, meta: dict) -> bool:
        """Going to sleep, the newest state did not get through: let the target go on from its last full copy."""
        copied_at = self.state.get(project.name).get("copied_at")
        if not copied_at or not meta.get("was_running"):
            return False
        when = time.strftime("%H:%M", time.localtime(copied_at))
        meta = dict(meta, failover=True, copy_time=when, partial=True)
        try:
            transport.nodehop("receive", project.name, "--from", self.me, "--meta", json.dumps(meta), timeout=15)
        except Exception as exc:
            self.runner.log(f"{project.name}: could not reach {target} either: {exc}")
            self._record(project.name, paused_for_sleep=True)
            return False
        self._record(project.name, owner=target, origin=self.me, reason="sleep", paused_for_sleep=False)
        self.runner.log(f"{project.name}: newest state did not fit in the time before sleep; "
                        f"{target} resumes from the copy of {when}")
        return True

    def _push(self, project: Project, module: Module, meta: dict, transport: SSHTransport,
              deadline: Optional[float] = None) -> None:
        def budget() -> float:
            if deadline is None:
                return 1800
            left = deadline - time.monotonic()
            if left <= 1:
                raise TimeoutError("no time left before sleep")
            return left

        where = transport.prepare(project.name, project.module, project.path, str(Path.home()))
        remote_path, remote_inbox = where["path"], where["inbox"]
        if remote_path != project.path:
            self.runner.log(f"{project.name}: {project.path} here -> {remote_path} on {transport.peer.name}")
        if where.get("backup"):
            self.runner.log(f"{project.name}: {remote_path} already held files on {transport.peer.name}: "
                            f"kept there in {where['backup']}")
        transport.push_dir(Path(project.path), remote_path, delete=True, excludes=self.config.excludes, timeout=budget())
        for label, local in module.payload(project, meta):
            # --delete keeps the inbox an exact copy, so nothing stale gets re-imported.
            transport.push_dir(local, f"{remote_inbox}/{label}", delete=True, timeout=budget())

    # ---- prepare (target side, called over SSH before files are sent) --------
    def prepare(self, name: str, module: str, origin_path: str, origin_home: Optional[str]) -> dict:
        """Say where `name` lives on this machine, registering it if it is new here."""
        check_project_name(name)
        path = self.config.local_path_for(name, origin_path, origin_home)
        where = {"path": path, "inbox": str(self.inbox(name)), "machine": self.me}
        if name not in self.config.projects:
            self.config.projects[name] = Project(name=name, path=path, module=module)
            if self.runner.dry_run:
                self.runner.log(f"[dry-run] would track {name} at {path}")
            else:
                self.config.save()
                self.runner.log(f"{name}: new project here, tracked at {path}")
            kept = self._set_aside_existing(name, f"what was in {path} on {self.me} before NodeHop first copied "
                                                  f"the project '{name}' there")
            if kept:
                where["backup"] = str(kept)
        where["owner"] = self.owner(name)
        return where

    def _set_aside_existing(self, name: str, why: str) -> Optional[Path]:
        """A project new to this machine is about to be copied over a folder that already
        holds files (another clone, an unrelated folder of the same name): keep them."""
        folder = Path(self.config.project(name).path)
        try:
            if not folder.is_dir() or not any(folder.iterdir()):
                return None
        except OSError:
            return None
        return self.backup(name, why)

    # ---- receive (target side, called over SSH) -----------------------------
    def receive(self, name: str, origin: str, meta: Dict) -> None:
        with locked():
            self._take(name, origin, meta)
        self.runner.log(f"{name}: received from {origin}")

    def _take(self, name: str, origin: str, meta: Dict, reason: str = "received") -> None:
        """Put what arrived in the inbox in place, become the owner, resume if it was running."""
        project = self.config.project(name)
        if meta.get("command") and project.command != meta["command"] and not self.runner.dry_run:
            project.command = meta["command"]  # the command travels with the project
            self.config.save()
        module = self.module(project)
        module.stop(project)  # never leave a stale copy running next to the new one
        module.accept_payload(project, self.inbox(name), meta)
        self._record(name, owner=self.me, origin=origin, reason=reason, session_id=meta.get("session_id"))
        if meta.get("was_running") and module.should_resume(meta):
            module.start(project, meta, resume=True)

    # ---- pull: fetch a project back from its current owner ---------------------
    # Only this machine opens connections: the other one never needs to reach it,
    # so a laptop needs no SSH server of its own (only the always-on machine does).
    def pull(self, names: Iterable[str]) -> List[str]:
        done = []
        with locked():
            self.state.reload()  # another process (on-wake, sync) may have pulled it meanwhile
            for name in names:
                owner = self.owner(name)
                if owner == self.me:
                    self.runner.log(f"{name}: already here")
                    continue
                if self._pull_one(name, owner):
                    done.append(name)
        return done

    def _pull_one(self, name: str, owner: str) -> bool:
        transport = self.transport(owner)
        self.runner.log(f"{name}: taking it back from {owner}")
        try:
            result = transport.nodehop("release", name, "--to", self.me, "--json", timeout=120, mutating=not self.runner.dry_run)
        except Exception as exc:
            self.runner.log(f"{name}: {owner} could not release it: {exc}")
            return False
        if self.runner.dry_run:
            self.runner.log(f"{name}: [dry-run] would copy it back from {owner} and resume it here")
            return True
        meta = json.loads(result.stdout.strip().splitlines()[-1])
        if name not in self.config.projects:  # started over there: give it a home here
            path = self.config.local_path_for(name, meta["path"], meta.get("home"))
            self.config.projects[name] = Project(name=name, path=path, module=meta.get("module", "claude-code"))
            self.config.save()
            self._set_aside_existing(name, f"what was in {path} on {self.me} before NodeHop first copied "
                                           f"the project '{name}' there from {owner}")
        project = self.config.project(name)
        module = self.module(project)
        try:
            transport.pull_dir(meta["path"], Path(project.path), delete=True, excludes=self.config.excludes)
            for label, remote in module.payload(project, meta):
                transport.pull_dir(str(remote), self.inbox(name) / label, delete=True)
            transport.nodehop("released", name, "--to", self.me)
        except Exception as exc:  # the work stays over there: restart it where it was
            self.runner.log(f"{name}: pulling from {owner} failed: {exc}")
            if meta.get("was_running"):
                transport.nodehop("start", name, "--resume", check=False)
            return False
        self._take(name, "", meta, reason="pulled")
        self.runner.log(f"{name}: back on {self.me}")
        return True

    # ---- release (owner side, called over SSH by the machine pulling) ---------------
    def release(self, name: str, to: str) -> dict:
        """Stop the agent and describe the project so `to` can copy it. Ownership moves on `released`."""
        project = self.config.project(name)
        if self.owner(name) != self.me:
            raise RuntimeError(f"{name} is not on {self.me} (owner: {self.owner(name)})")
        module = self.module(project)
        with locked():
            was_busy = module.is_running(project) and module.is_busy(project)
            was_running = module.stop(project)
            meta = module.snapshot(project)
        meta.update({"was_running": was_running, "was_busy": was_busy, "home": str(Path.home()),
                     "module": project.module, "reason": "pull"})
        state = ("working" if was_busy else "idle") if was_running else "not running"
        self.runner.log(f"{name}: released for {to} (agent was {state})")
        return meta

    def released(self, name: str, to: str) -> None:
        self._record(name, owner=to, origin="", reason="pulled", conflict=None)
        self.runner.log(f"{name}: now on {to}")

    def away_from_home(self) -> List[str]:
        """Projects this machine sent away when it went to sleep, to take back now it is awake."""
        return [
            name
            for name in self.config.projects
            if self.owner(name) != self.me
            and self.state.get(name).get("origin") == self.me
            and self.state.get(name).get("reason") == "sleep"
        ]

    def reclaim(self, attempts: int = 1, wait: float = 10.0) -> List[str]:
        """Settle fallbacks and pull back what went away at sleep, retrying while the network comes back."""
        back: List[str] = []
        pending = set(self.config.peers)
        for attempt in range(attempts):
            for peer in sorted(pending):
                if not self.transport(peer).is_up():
                    continue
                back += self.reconcile(peer)
                due = [n for n in self.away_from_home() if self.owner(n) == peer]
                if due:
                    back += self.pull(due)
                pending.discard(peer)
            if not pending:
                break
            if attempt < attempts - 1:
                self.runner.sleep(wait)
        return back

    # ---- pre-sync: keep the target warm so the sleep handoff is fast -----------
    def sync(self, target: str, force_copy: bool = False) -> None:
        """Primary, every 30 s: settle conflicts, take back what is due, say "alive",
        and every `presync_seconds` also pre-copy the active projects."""
        if self.me == self.config.primary:
            self.reclaim()  # awake again: anything sent away at sleep comes home first
        transport = self.transport(target)
        if not transport.is_up():
            self.runner.log(f"sync: {target} unreachable, skipped")
            return
        now = time.time()
        copy_due = force_copy or now - self.state.local().get("last_copy", 0) >= self.config.presync_seconds
        metas: Dict[str, dict] = {}
        light = {}
        for name in self.active_here():
            project = self.config.project(name)
            module = self.module(project)
            running = module.is_running(project)
            light[name] = {"was_running": running, "was_busy": running and module.is_busy(project), "copied": False}
        # A copy can take minutes on a slow link: keep saying "alive" meanwhile, or the
        # server would think this machine is gone and start a fallback.
        stop_beating = threading.Event()

        def keep_beating() -> None:
            while not stop_beating.wait(self.config.beat_seconds):
                transport.nodehop("heartbeat", "--from", self.me, "--meta", json.dumps(light),
                                  check=False, timeout=20)

        beater = threading.Thread(target=keep_beating, daemon=True)
        if copy_due:
            beater.start()
        failed: Dict[str, str] = {}
        try:
            with locked(role="sync"):
                for name in self.active_here():
                    project = self.config.project(name)
                    module = self.module(project)
                    running = module.is_running(project)
                    busy = running and module.is_busy(project)
                    meta = {"was_running": running, "was_busy": busy, "copied": False}
                    if copy_due:
                        try:
                            full = module.snapshot(project)
                            full.update({"was_running": running, "was_busy": busy, "copied": True})
                            self._push(project, module, full, transport)
                            meta = full
                        except Exception as exc:
                            # One project that cannot be copied (folder gone, unreadable file) must not
                            # keep the others from being copied, nor this machine from saying "alive":
                            # the server would start a fallback while we are awake and working.
                            failed[name] = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                            self.runner.log(f"{name}: not copied to {target}: {exc}")
                    metas[name] = meta
        finally:
            stop_beating.set()
        if copy_due and not self.runner.dry_run:
            self.state.update_local(last_copy=now)
        # The heartbeat comes last: it vouches that the copies above are complete.
        transport.nodehop("heartbeat", "--from", self.me, "--meta", json.dumps(metas), timeout=60)
        if not self.runner.dry_run:
            for name, meta in metas.items():
                if meta.get("copied"):
                    self.state.update(name, copied_at=now)
        if failed:
            raise RuntimeError("not copied to " + target + ": "
                               + "; ".join(f"{name} ({why})" for name, why in sorted(failed.items())))

    # ---- fallback: the primary vanished without going to sleep -------------------
    def heartbeat(self, origin: str, metas: Dict[str, dict]) -> None:
        """Server side: the primary is alive, and here is what it was doing at its last pre-sync."""
        now = time.time()
        if self.runner.dry_run:
            return
        if Config.path().exists():
            self.config = Config.load()
        self.state.update_peer(origin, last_seen=now)
        for name in self.config.projects:
            entry = self.state.get(name)
            meta = metas.get(name)
            if meta is None:
                if entry.get("presync"):  # switched off, or no longer on the primary: nothing to cover
                    self.state.update(name, presync=None)
            elif meta.get("copied"):
                self.state.update(name, presync=meta, presync_at=now)
            elif entry.get("presync"):
                self.state.update(name, presync=dict(entry["presync"], was_busy=meta.get("was_busy")))

    def failover_tick(self, now: Optional[float] = None) -> List[str]:
        """Server side: resume, from the last pre-sync, the work of a primary that went silent."""
        now = now or time.time()
        self.state.reload()
        if Config.path().exists():
            self.config = Config.load()  # projects registered since the watcher started
        primary = self.config.primary
        limit = self.config.failover_minutes * 60
        if not primary or primary == self.me or limit <= 0:
            return []
        seen = self.state.peer(primary).get("last_seen")
        if not seen or now - seen < limit:
            return []
        taken = []
        for name in list(self.config.projects):
            entry = self.state.get(name)
            presync = entry.get("presync") or {}
            if self.owner(name) != primary or not presync.get("was_busy"):
                continue  # not the primary's, or nothing was in progress there
            minutes = int((now - seen) // 60)
            self.runner.log(f"{name}: no news from {primary} for {minutes} min, taking over from its last pre-sync")
            meta = dict(presync, was_running=True, failover=True,
                        copy_time=time.strftime("%H:%M", time.localtime(entry.get("presync_at", seen))))
            with locked():
                self._take(name, primary, meta, reason="failover")
                self._record(name, failover_at=now)
            taken.append(name)
        return taken

    def claims(self) -> Dict[str, dict]:
        """What this machine runs on behalf of others after a fallback (asked by the primary)."""
        self.state.reload()
        out = {}
        for name, project in self.config.projects.items():
            entry = self.state.get(name)
            if self.owner(name) != self.me or entry.get("reason") != "failover":
                continue
            since = entry.get("failover_at") or 0
            copied = entry.get("presync_at")
            out[name] = {"owner": self.me, "reason": "failover", "origin": entry.get("origin"),
                         "since": since, "copy_time": time.strftime("%H:%M", time.localtime(copied)) if copied else None,
                         "progress": self.module(project).progress(project, since)}
        return out

    def backup(self, name: str, why: str) -> Optional[Path]:
        """Keep this machine's copy of a project (files + conversation) before it is overwritten."""
        project = self.config.project(name)
        dest = self._backup_folder(name)
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would back up {name} to {dest}")
            return dest
        source = Path(project.path)
        if source.is_dir():
            shutil.copytree(source, dest / "project", symlinks=True,
                            ignore=shutil.ignore_patterns(*self.config.excludes))
        module = self.module(project)
        for label, local in module.payload(project, module.snapshot(project)):
            if Path(local).is_dir():
                shutil.copytree(local, dest / label)
        self.runner.log(f"{name}: kept a copy of this machine's version in {dest}")
        self._finish_backup(name, dest, why)
        return dest

    def _backup_folder(self, name: str) -> Path:
        """Where to set aside one more version of a project (the folder does not exist yet)."""
        dest = home_dir() / "backups" / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
        n = 2
        while dest.exists():  # two backups in the same second
            dest = dest.with_name(f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{n}")
            n += 1
        return dest

    def _finish_backup(self, name: str, dest: Path, why: str) -> None:
        """Note why this version was set aside, then drop the project's oldest ones."""
        (dest / "WHY.txt").parent.mkdir(parents=True, exist_ok=True)
        (dest / "WHY.txt").write_text(why + "\n")
        # Backups hold full copies of the project (secrets included): do not let them pile up.
        # (Only this project's: "app-*" would also match the backups of "app-web".)
        mine = re.compile(re.escape(name) + r"-\d{8}-\d{6}(-\d+)?")
        others = sorted((p for p in dest.parent.iterdir() if p.is_dir() and p != dest and mine.fullmatch(p.name)),
                        key=lambda p: p.stat().st_mtime)
        keep_others = max(0, self.config.backups_keep - 1)
        for stale in others[:len(others) - keep_others]:
            shutil.rmtree(stale, ignore_errors=True)

    def ask_person(self, name: str) -> None:
        """Show the conflict window on this desktop (falls back to a plain notification)."""
        if self.runner.dry_run:
            return
        try:
            shown = gui.ask_conflict(self.conflict_report(name))
        except Exception as exc:
            self.runner.log(f"{name}: could not open the conflict window: {exc}")
            shown = False
        if not shown:
            gui.notify(f"Two agents on {name}", f"Two agents worked in parallel. Run: nodehop resolve {name}")

    def pause(self, name: str) -> None:
        """Server side: stop our copy of the agent while the person decides (files and conversation stay)."""
        project = self.config.project(name)
        with locked():
            self.module(project).stop(project)
            self._record(name, conflict=True)
        self.runner.log(f"{name}: agent paused, waiting for the person to choose which version to keep")

    def progress(self, name: str, since: float) -> dict:
        project = self.config.project(name)
        return self.module(project).progress(project, since)

    def conflict_report(self, name: str) -> dict:
        """Primary: both sides' progress since the server took over."""
        conflict = self.state.get(name).get("conflict") or {}
        if not conflict:
            raise RuntimeError(f"{name}: no conflict to resolve")
        peer, since = conflict["peer"], conflict.get("since") or 0
        project = self.config.project(name)
        here = self.module(project).progress(project, since)
        result = self.transport(peer).nodehop("progress", name, "--since", str(since), timeout=60, mutating=False)
        there = json.loads(result.stdout.strip().splitlines()[-1])
        return {"project": name, "since": since, "copy_time": conflict.get("copy_time"), "here": dict(here, machine=self.me),
                "there": dict(there, machine=peer)}

    def resolve(self, name: str, keep: str) -> dict:
        """Primary: settle a conflict. keep = here | there | merge (here, briefed on the other's work)."""
        conflict = self.state.get(name).get("conflict") or {}
        if not conflict:
            raise RuntimeError(f"{name}: no conflict to resolve")
        peer = conflict["peer"]
        project = self.config.project(name)
        module = self.module(project)
        transport = self.transport(peer)
        result = {"project": name, "kept": keep}
        if keep in ("here", "merge"):
            if keep == "merge":
                # Fetch the other version next to the project before the server sets it aside.
                there = self._backup_folder(name)
                meta = json.loads(transport.nodehop("release", name, "--to", self.me, "--json", timeout=120)
                                  .stdout.strip().splitlines()[-1])
                transport.pull_dir(meta["path"], there / "project", delete=False, excludes=self.config.excludes)
                for label, remote in module.payload(project, meta):
                    transport.pull_dir(str(remote), there / label, delete=False)
                self._finish_backup(name, there, f"version on {peer}, set aside: the person kept {self.me}'s "
                                                 "and briefed it on this one")
                result["other_version"] = str(there)
            transport.nodehop("abandon", name, "--to", self.me, timeout=120)
            self._record(name, conflict=None, reason="kept")
            if keep == "merge":
                labels = [label for label, _ in module.payload(project, meta)]
                report = self.conflict_brief(name, peer, conflict.get("since"), result["other_version"], labels)
                result["briefed"] = module.send_message(project, report)
            self.runner.log(f"{name}: kept {self.me}'s version" + (" and briefed it on " + peer + "'s work" if keep == "merge" else ""))
        elif keep == "there":
            was_running = module.is_running(project)
            module.stop(project)
            result["backup"] = str(self.backup(name, f"version on {self.me}, set aside: the person kept {peer}'s"))
            self._record(name, owner=peer, origin=self.me, reason="failover", conflict=None)
            self.pull([name])
            if was_running and not module.is_running(project):
                self.start(name, resume=True)
            self.runner.log(f"{name}: kept {peer}'s version")
        else:
            raise ValueError("keep must be here, there or merge")
        return result

    @staticmethod
    def conflict_brief(name: str, peer: str, since, other: str, labels: Iterable[str] = ("claude",)) -> str:
        when = time.strftime("%H:%M", time.localtime(since)) if since else "a while"
        talk = "".join(f" and its conversation in {other}/{label}" for label in list(labels)[:1])
        return (
            f"NodeHop: while this machine was unreachable, another copy of you kept working on this task on "
            f"{peer} since {when}. The person chose to keep your version and give you the other one's work. "
            f"Its full project is in {other}/project{talk}. Compare it with this "
            f"project (for example: diff -ru --exclude=.git {other}/project .), bring in what is useful without "
            f"redoing what is already done here, then carry on with the task."
        )

    def abandon(self, name: str, to: str) -> None:
        """Server side: the primary came back with the agent still alive there; its version wins."""
        project = self.config.project(name)
        with locked():
            self.module(project).stop(project)
            self.backup(name, f"work done on {self.me} during a fallback, set aside because {to} came back "
                               f"with its agent still running")
            self._record(name, owner=to, origin="", reason="abandoned", conflict=None)
        self.runner.log(f"{name}: handed back to {to}, fallback work set aside")

    def reconcile(self, peer: str) -> List[str]:
        """Primary, when it reaches the server: settle projects the server took over while it was silent.

        Rule: the machine whose agent is still alive wins (the primary was only
        offline); otherwise the server's version wins (the primary had crashed or
        lost power). The losing version is always kept in a backup folder.
        """
        transport = self.transport(peer)
        result = transport.nodehop("claims", "--json", check=False, timeout=60, mutating=False)
        if result.returncode != 0:
            return []
        try:
            claims = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return []
        back = []
        for name, claim in claims.items():
            # on-wake and the 30 s sync both come here: decide under the lock, on the state as it
            # is now, so the second one sees what the first one did instead of doing it again.
            with locked():
                self.state.reload()
                if name not in self.config.projects or self.owner(name) != self.me or self.in_conflict(name):
                    continue
                project = self.config.project(name)
                both_alive = self.module(project).is_running(project)
                if both_alive:
                    self._record(name, conflict={"peer": peer, "since": claim.get("since"),
                                                 "copy_time": claim.get("copy_time"), "detected": time.time()})
                else:
                    self.runner.log(f"{name}: {peer} took over while this machine was down: its version wins")
                    self.backup(name, f"version on {self.me} when {peer} had taken over (fallback)")
                    self._record(name, owner=peer, origin=self.me, reason="failover")
            if both_alive:
                # Two agents worked in parallel. Pause the server's (the person is here) and ask.
                self.runner.log(f"{name}: {peer} took over while this machine was unreachable and both agents "
                                f"kept working: pausing {peer}'s, waiting for `nodehop resolve`")
                try:
                    transport.nodehop("pause", name, timeout=120)
                except Exception:
                    self._record(name, conflict=None)  # not paused: the next sync tries again
                    raise
                self.ask_person(name)
            else:
                back += self.pull([name])  # takes the lock itself
        return back

    # ---- lid events ------------------------------------------------------------
    def on_sleep(self, target: Optional[str] = None) -> List[str]:
        names = self.active_here()
        if not names or self.me != self.config.primary:
            return []
        deadline = time.monotonic() + self.config.sleep_budget_seconds
        return self.handoff(names, self.config.target(target), reason="sleep", deadline=deadline)

    def on_wake(self, attempts: int = 12, wait: float = 10.0) -> List[str]:
        """Kill stale local copies, then take back what was sent away at sleep (retrying ~2 min)."""
        for name, project in self.config.projects.items():
            if self.owner(name) != self.me:
                self.module(project).stop(project)
        if self.me != self.config.primary:
            return []
        back = self.reclaim(attempts=attempts, wait=wait)
        # Work stopped for a sleep handoff that never went through: start it again here.
        for name, project in self.config.projects.items():
            if self.owner(name) == self.me and self.state.get(name).get("paused_for_sleep"):
                target = self._default_target()
                if target and self._took_it(project, self.transport(target), target):
                    # The handoff did go through and only its answer was lost when this machine
                    # fell asleep: the work is over there, bring it home like any other.
                    self._record(name, owner=target, origin=self.me, reason="sleep", paused_for_sleep=False)
                    self.runner.log(f"{name}: {target} had received it at sleep after all")
                    back += self.pull([name])
                    continue
                self._record(name, paused_for_sleep=False)
                self.start(name, resume=True)
                self.runner.log(f"{name}: the handoff at sleep did not happen, resumed here")
                back.append(name)
        return back

    def _default_target(self) -> Optional[str]:
        try:
            return self.config.target()
        except Exception:
            return None

    # ---- watcher (server): fallback when the primary goes silent --------------------
    def watch(self, once: bool = False) -> None:
        self.runner.log(f"watch: started on {self.me}, checking every {self.config.poll_seconds}s "
                        f"(fallback after {self.config.failover_minutes} min of silence)")
        while True:
            try:
                self.failover_tick()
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
