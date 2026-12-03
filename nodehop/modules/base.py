"""Base class for task modules, with the tmux plumbing they share.

Every agent NodeHop manages runs inside a tmux session called `nh-<project>`,
so it keeps running with no terminal attached and can be stopped cleanly
before a handoff.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

from nodehop.config import Config, Project
from nodehop.runner import Runner


class Module:
    name = ""

    def __init__(self, config: Config, runner: Runner):
        self.config = config
        self.runner = runner

    # ---- what each module implements -----------------------------------
    def snapshot(self, project: Project) -> dict:
        """Metadata the other machine needs to resume (called after stop)."""
        return {}

    def extra_transfers(self, project: Project, meta: dict) -> List[Tuple[Path, str]]:
        """Directories outside the project to copy: (local dir, remote dir)."""
        return []

    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        raise NotImplementedError

    # ---- shared tmux lifecycle --------------------------------------------
    @staticmethod
    def session(project: Project) -> str:
        return f"nh-{project.name}"

    def is_running(self, project: Project) -> bool:
        result = self.runner.run(
            ["tmux", "has-session", "-t", f"={self.session(project)}"], check=False, mutating=False
        )
        return result.returncode == 0

    def start(self, project: Project, meta: dict, resume: bool) -> None:
        if self.is_running(project):
            self.runner.log(f"{project.name}: already running in tmux session {self.session(project)}")
            return
        argv = self.command(project, meta, resume)
        self.runner.run(
            ["tmux", "new-session", "-d", "-s", self.session(project), "-c", project.path, *argv]
        )
        self.runner.log(f"{project.name}: started in tmux session {self.session(project)}")

    def stop(self, project: Project, grace_seconds: float = 6.0) -> bool:
        """Ask the agent to exit (Ctrl-C twice), then kill the session. Returns True if it was running."""
        if not self.is_running(project):
            return False
        target = f"={self.session(project)}"
        for _ in range(2):
            self.runner.run(["tmux", "send-keys", "-t", f"{target}:", "C-c"], check=False)
            self.runner.sleep(0.5)
        waited = 0.0
        while waited < grace_seconds and self.is_running(project) and not self.runner.dry_run:
            self.runner.sleep(0.5)
            waited += 0.5
        self.runner.run(["tmux", "kill-session", "-t", target], check=False)
        self.runner.log(f"{project.name}: stopped")
        return True
