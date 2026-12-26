"""Generic module: any long-running command (a training script, a simulation, a build).

The command runs in NodeHop's tmux session. To stop it, NodeHop sends one
Ctrl-C (SIGINT) and waits up to `stop_grace` seconds for it to save its state
and exit; then it kills the session. On the other machine the same command is
started again with NODEHOP_RESUMED=1: the program resumes from its own
checkpoints, which live in the project folder and travel with it.
`nodehop.train` gives Python scripts all of this in a few lines.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List

import nodehop
from nodehop.config import Project
from nodehop.modules.base import Module, tmux


class CommandModule(Module):
    name = "command"
    stop_grace = 45.0  # seconds to write a checkpoint before being killed

    def snapshot(self, project: Project) -> dict:
        return {"path": project.path, "command": project.command}

    def should_resume(self, meta: dict) -> bool:
        return bool(meta.get("was_busy", True))  # a finished job is not started again

    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        if not project.command:
            raise RuntimeError(f"{project.name}: no command set (nodehop on --command '...')")
        # The pane stays open after the command ends, so its last lines can still be read.
        return ["sh", "-c", f'{project.command}; code=$?; echo; echo "[nodehop] command finished (exit $code)"; exec sleep 86400']

    def environment(self, project: Project, meta: dict, resume: bool) -> dict:
        env = super().environment(project, meta, resume)
        # `from nodehop import train` works in any virtualenv the command uses.
        package_root = str(Path(nodehop.__file__).resolve().parent.parent)
        env["PYTHONPATH"] = package_root + (":" + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def is_busy(self, project: Project) -> bool:
        # Busy while the command itself runs (not just the pane that shows its last words).
        # A session that is gone is not busy: on Linux, the Ctrl-C also ends the wrapping shell.
        if not self.is_running(project):
            return False
        return "[nodehop] command finished" not in self.screen(project)

    def stop(self, project: Project, attempts: int = 1, interval: float = 0.5, grace_seconds: float = 0.0) -> bool:
        if not self.is_running(project):
            return False
        target = f"={self.session(project)}"
        if self.is_busy(project):
            self.runner.run(tmux("send-keys", "-t", f"{target}:", "C-c"), check=False)
            waited = 0.0
            while waited < self.stop_grace and not self.runner.dry_run and self.is_running(project) \
                    and self.is_busy(project):
                self.runner.sleep(0.5)
                waited += 0.5
        if self.is_running(project):
            self.runner.run(tmux("kill-session", "-t", target), check=False)
        self.runner.log(f"{project.name}: stopped")
        return True

    def progress(self, project: Project, since: float) -> dict:
        info = super().progress(project, since)
        path = Path(project.path) / ".nodehop" / "progress.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return info
        bits = [f"{k} {data[k]}" for k in ("step", "total", "loss", "epoch") if k in data]
        info.update(task=project.command, last_action=", ".join(bits) or None,
                    last_activity=max(filter(None, [info.get("last_activity"), data.get("time")]), default=None),
                    training=data)
        return info
