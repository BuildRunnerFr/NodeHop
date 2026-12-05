"""Base class for task modules, with the tmux plumbing they share.

Every agent NodeHop manages runs inside a tmux session called `nh-<project>`
on NodeHop's own tmux server (`tmux -L nodehop`), so it keeps running with no
terminal attached, can be stopped cleanly before a handoff, and never mixes
with the person's own tmux sessions.

Where that server runs matters:
- macOS: an agent started from an SSH session cannot read the login keychain,
  so Claude Code reports "Not logged in". NodeHop's tmux server is therefore
  started by launchd inside the graphical session (a LaunchAgent), which has
  the keychain; sessions created over SSH are spawned by that server.
- Linux: started from SSH, tmux would be killed at logout where logind kills
  user processes, so it is started in a systemd user scope.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import List, Tuple

from nodehop.config import Config, Project, session_key
from nodehop.runner import Runner
from nodehop.system import has_systemd_run, os_name

TMUX_SOCKET = "nodehop"
TMUX_AGENT_LABEL = "dev.nodehop.tmux"


def changed_files(root: str, since: float, excludes: List[str]) -> List[Tuple[str, float]]:
    """Files under `root` modified after `since`, as (relative path, mtime)."""
    out: List[Tuple[str, float]] = []
    skip = set(excludes) | {".git"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            if f in skip:
                continue
            full = os.path.join(dirpath, f)
            try:
                mtime = os.stat(full).st_mtime
            except OSError:
                continue
            if mtime >= since:
                out.append((os.path.relpath(full, root), mtime))
    return out


def tmux(*args: str) -> List[str]:
    return ["tmux", "-L", TMUX_SOCKET, *args]


class Module:
    name = ""

    def __init__(self, config: Config, runner: Runner):
        self.config = config
        self.runner = runner

    # ---- what each module implements -----------------------------------
    def snapshot(self, project: Project) -> dict:
        """Metadata the other machine needs to resume (called after stop)."""
        return {}

    def payload(self, project: Project, meta: dict) -> List[Tuple[str, Path]]:
        """Directories outside the project to send along: (label, local dir).

        Each one lands in the receiver's inbox under <label>/, and
        accept_payload() puts it in place there (paths may differ per machine).
        """
        return []

    def accept_payload(self, project: Project, inbox: Path, meta: dict) -> None:
        """Receiver side: move what payload() sent from the inbox into place."""

    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        raise NotImplementedError

    def should_resume(self, meta: dict) -> bool:
        """After a handoff, start it again over there? (Claude Code: reopen even if idle.)"""
        return True

    def environment(self, project: Project, meta: dict, resume: bool) -> dict:
        """Variables for the agent's process (tmux new-session -e)."""
        return {"NODEHOP_MACHINE": self.config.machine, "NODEHOP_RESUMED": "1" if resume else "0"}

    # ---- shared tmux lifecycle --------------------------------------------
    @staticmethod
    def session(project: Project) -> str:
        # Not the bare name: `-t =nh-example.com` would never be found (see session_key).
        return "nh-" + session_key(project.name)

    def is_running(self, project: Project) -> bool:
        result = self.runner.run(tmux("has-session", "-t", f"={self.session(project)}"), check=False, mutating=False)
        return result.returncode == 0

    def screen(self, project: Project) -> str:
        """What the agent's terminal shows right now (empty if not running)."""
        result = self.runner.run(
            tmux("capture-pane", "-p", "-t", f"={self.session(project)}:"), check=False, mutating=False
        )
        return result.stdout if result.returncode == 0 else ""

    def is_busy(self, project: Project) -> bool:
        """Was the agent in the middle of something? Modules that can tell override this.

        True means "resume and tell it to carry on" (costs a turn); False means
        "reopen the conversation and wait" (costs nothing).
        """
        return True

    def progress(self, project: Project, since: float) -> dict:
        """How far this machine's copy got since `since` (epoch): shown when two agents ran in parallel."""
        files = sorted(changed_files(project.path, since, self.config.excludes), key=lambda x: -x[1])
        running = self.is_running(project)
        details = []
        for rel, _ in files[:5]:
            full = os.path.join(project.path, rel)
            try:
                if os.path.getsize(full) <= 2_000_000:
                    with open(full, "rb") as fh:
                        details.append({"path": rel, "lines": fh.read().count(b"\n")})
                    continue
            except OSError:
                pass
            details.append({"path": rel, "lines": None})
        return {"running": running, "busy": running and self.is_busy(project), "actions": None,
                "last_activity": max((m for _, m in files), default=None), "last_message": None,
                "files": [f for f, _ in files][:5], "file_details": details, "files_count": len(files)}

    def send_message(self, project: Project, text: str) -> bool:
        """Type a message into the agent's terminal (it is queued if the agent is busy)."""
        if not self.is_running(project):
            return False
        target = f"={self.session(project)}:"
        self.runner.run(tmux("send-keys", "-t", target, "-l", text), check=False)
        self.runner.run(tmux("send-keys", "-t", target, "Enter"), check=False)
        return True

    def ensure_server(self) -> None:
        """macOS: make sure NodeHop's tmux server lives in the graphical session (keychain access)."""
        if os_name() != "macos":
            return
        domain = f"gui/{os.getuid()}"
        if self.runner.run(["launchctl", "print", f"{domain}/{TMUX_AGENT_LABEL}"], check=False, mutating=False).returncode == 0:
            return
        from nodehop.hooks import launch_agent  # avoid a module cycle at import time

        home = Path.home()
        path = ":".join(p.replace("$HOME", str(home)) for p in self.config.extra_path) + ":/usr/bin:/bin:/usr/sbin:/sbin"
        tmux_bin = shutil.which("tmux", path=path) or "tmux"
        plist = home / "Library" / "LaunchAgents" / f"{TMUX_AGENT_LABEL}.plist"
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would start NodeHop's tmux server in the graphical session ({plist})")
            return
        if self.runner.run(["tmux", "-L", TMUX_SOCKET, "list-sessions"], check=False, mutating=False).returncode == 0:
            # A server started outside launchd (e.g. from SSH) would hand out sessions without keychain access.
            self.runner.log("tmux -L nodehop is running outside the graphical session: agents there may not be logged in")
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(launch_agent(TMUX_AGENT_LABEL, [tmux_bin, "-L", TMUX_SOCKET, "-D"], self.config.extra_path, None))
        result = self.runner.run(["launchctl", "bootstrap", domain, str(plist)], check=False)
        if result.returncode != 0:
            self.runner.log(
                "no graphical session open here (nobody logged in on the screen): the agent may not reach "
                "the keychain and report 'Not logged in'. Turn on automatic login for this user."
            )
            return
        socket = Path(f"/tmp/tmux-{os.getuid()}") / TMUX_SOCKET
        for _ in range(20):
            if socket.exists():
                break
            self.runner.sleep(0.25)

    def start(self, project: Project, meta: dict, resume: bool) -> None:
        if self.is_running(project):
            self.runner.log(f"{project.name}: already running in tmux session {self.session(project)}")
            return
        self.ensure_server()
        argv = self.command(project, meta, resume)
        env = [arg for k, v in self.environment(project, meta, resume).items() for arg in ("-e", f"{k}={v}")]
        new = tmux("new-session", "-d", "-s", self.session(project), "-c", project.path, *env, *argv)
        if has_systemd_run():
            # Linux: started from an SSH session, tmux would die at logout where logind kills
            # user processes; a scope of the user's systemd keeps it alive (with lingering on).
            if self.runner.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", *new], check=False).returncode == 0:
                self.runner.log(f"{project.name}: started in tmux session {self.session(project)}")
                return
        self.runner.run(new)
        self.runner.log(f"{project.name}: started in tmux session {self.session(project)}")

    def stop(self, project: Project, attempts: int = 6, interval: float = 0.4, grace_seconds: float = 2.0) -> bool:
        """Ask the agent to exit, then kill the session if it is still there. Returns True if it was running.

        Claude Code needs one Ctrl-C to interrupt its current step and two more to
        quit (measured: ~0.7 s when idle, ~1.4 s while working), so Ctrl-C is sent
        every `interval` seconds until the session is gone.
        """
        if not self.is_running(project):
            return False
        target = f"={self.session(project)}"
        for _ in range(attempts):
            self.runner.run(tmux("send-keys", "-t", f"{target}:", "C-c"), check=False)
            self.runner.sleep(interval)
            if self.runner.dry_run or not self.is_running(project):
                break
        waited = 0.0
        while waited < grace_seconds and not self.runner.dry_run and self.is_running(project):
            self.runner.sleep(0.25)
            waited += 0.25
        if self.runner.dry_run or self.is_running(project):
            self.runner.run(tmux("kill-session", "-t", target), check=False)
        self.runner.log(f"{project.name}: stopped")
        return True
