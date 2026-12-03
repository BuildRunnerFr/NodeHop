"""Claude Code module.

Claude Code keeps each conversation as a JSONL file under
~/.claude/projects/<encoded project path>/<session id>.jsonl, where the
encoded path is the absolute project path with every non-alphanumeric
character replaced by '-'. Moving that file (with the project at the same
path) lets `claude --resume <session id>` pick the conversation up on the
other machine.

This layout is Claude Code's internal format and may change between
versions, so the lookup falls back to scanning session files for their
recorded working directory.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from nodehop.config import Project
from nodehop.modules.base import Module


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def encode_project_path(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _session_cwd(session_file: Path, max_lines: int = 50) -> Optional[str]:
    try:
        with open(session_file, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if cwd:
                    return cwd
    except OSError:
        pass
    return None


def find_project_dir(project_path: str, home: Optional[Path] = None) -> Optional[Path]:
    projects = (home or claude_home()) / "projects"
    direct = projects / encode_project_path(project_path)
    if direct.is_dir():
        return direct
    if not projects.is_dir():
        return None
    wanted = os.path.normpath(project_path)
    for candidate in sorted(projects.iterdir()):
        if not candidate.is_dir():
            continue
        for session_file in candidate.glob("*.jsonl"):
            cwd = _session_cwd(session_file)
            if cwd and os.path.normpath(cwd) == wanted:
                return candidate
    return None


def latest_session(project_dir: Optional[Path]) -> Optional[str]:
    if not project_dir or not project_dir.is_dir():
        return None
    sessions = sorted(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return sessions[0].stem if sessions else None


class ClaudeCodeModule(Module):
    name = "claude-code"

    def snapshot(self, project: Project) -> dict:
        project_dir = find_project_dir(project.path)
        return {
            "session_id": latest_session(project_dir),
            "claude_dir": str(project_dir) if project_dir else None,
        }

    def extra_transfers(self, project: Project, meta: dict) -> List[Tuple[Path, str]]:
        claude_dir = meta.get("claude_dir")
        if not claude_dir:
            return []
        return [(Path(claude_dir), claude_dir)]

    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        argv = [self.config.claude_bin, *self.config.claude_args]
        if not resume:
            return argv
        session_id = meta.get("session_id")
        if session_id:
            return argv + ["--resume", session_id, self.config.resume_prompt]
        return argv + ["--continue", self.config.resume_prompt]
