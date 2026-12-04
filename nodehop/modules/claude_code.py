"""Claude Code module.

Claude Code keeps each conversation as a JSONL file under
~/.claude/projects/<encoded project path>/<session id>.jsonl, where the
encoded path is the absolute project path with every non-alphanumeric
character replaced by '-'. Copying that folder to the folder matching the
project's path on the other machine (and rewriting the `cwd` recorded in each
line when the path differs) lets `claude --resume <session id>` pick the
conversation up there.

This layout is Claude Code's internal format and may change between
versions, so the lookup falls back to scanning session files for their
recorded working directory.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import List, Optional, Tuple

from nodehop.config import Project
from nodehop.modules.base import Module


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def claude_settings_file() -> Path:
    """Claude Code's own state file, which records per-folder trust."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env) / ".claude.json" if env else Path.home() / ".claude.json"


def is_trusted(project_path: str) -> bool:
    try:
        data = json.loads(claude_settings_file().read_text())
    except (OSError, ValueError):
        return False
    return bool((data.get("projects") or {}).get(project_path, {}).get("hasTrustDialogAccepted"))


def mark_trusted(project_path: str) -> bool:
    """Record that the person trusts this folder, so a resumed agent is not stuck on the trust prompt.

    Only called when the folder was already trusted on the machine it came from.
    Returns True if the file changed.
    """
    path = claude_settings_file()
    try:
        data = json.loads(path.read_text())
    except OSError:
        data = {}
    except ValueError:
        return False  # never overwrite a file we cannot read
    projects = data.setdefault("projects", {})
    entry = projects.setdefault(project_path, {})
    if entry.get("hasTrustDialogAccepted"):
        return False
    entry["hasTrustDialogAccepted"] = True
    tmp = path.with_name(path.name + ".nodehop-tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)
    return True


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


NOT_REQUESTS = ("NodeHop", "This session is being continued", "Caveat:", "<")


def _is_request(text: str) -> bool:
    """A message the person typed (not a NodeHop prompt, a context summary or a command echo)."""
    text = text.strip()
    return bool(text) and not text.startswith(NOT_REQUESTS)


def _describe_tool(block: dict) -> str:
    """One line for a tool call: the command it ran, or the file it touched."""
    data = block.get("input") or {}
    for key in ("command", "file_path", "path", "pattern", "url", "description"):
        if isinstance(data.get(key), str) and data[key].strip():
            return " ".join(data[key].split())[:120]
    return block.get("name", "tool")


def _epoch(stamp) -> Optional[float]:
    """Claude Code timestamps look like 2026-12-04T13:44:27.123Z."""
    if not isinstance(stamp, str):
        return None
    try:
        from datetime import datetime, timezone

        return datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _rebase(value: str, old: str, new: str) -> str:
    if value == old:
        return new
    if value.startswith(old.rstrip("/") + "/"):
        return new.rstrip("/") + value[len(old.rstrip("/")):]
    return value


def _rebase_cwd_keys(obj, old_root: str, new_root: str) -> bool:
    """Rebase every value stored under a key named `cwd`, at any depth. Returns True if any changed."""
    changed = False
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "cwd" and isinstance(value, str):
                new = _rebase(value, old_root, new_root)
                if new != value:
                    obj[key] = new
                    changed = True
            elif isinstance(value, (dict, list)):
                changed = _rebase_cwd_keys(value, old_root, new_root) or changed
    elif isinstance(obj, list):
        for value in obj:
            changed = _rebase_cwd_keys(value, old_root, new_root) or changed
    return changed


def rewrite_session_file(path: Path, old_root: str, new_root: str) -> int:
    """Point the `cwd` of every line at the new project path. Returns lines changed.

    Only values under `cwd` keys are touched (top-level and tool metadata):
    message content is left as is (some blocks are signed, and the resume
    prompt tells the agent the project moved).
    """
    if old_root == new_root:
        return 0
    changed = 0
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            stripped = line.rstrip("\n")
            try:
                obj = json.loads(stripped)
            except ValueError:
                out.append(line)
                continue
            if _rebase_cwd_keys(obj, old_root, new_root):
                changed += 1
                out.append(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
                continue
            out.append(line)
    if changed:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text("".join(out), encoding="utf-8")
        tmp.replace(path)
    return changed


# What Claude Code's terminal shows while it works, or while it waits on a permission
# (both mean the task is not finished). Idle at its prompt, none of these appear.
BUSY_MARKERS = ("esc to interrupt", "do you want to proceed", "esc to cancel")


class ClaudeCodeModule(Module):
    name = "claude-code"

    def progress(self, project: Project, since: float) -> dict:
        info = super().progress(project, since)
        project_dir = find_project_dir(project.path)
        session = latest_session(project_dir)
        if not session:
            return info
        tools, texts, first, last = 0, [], None, None
        task, last_action = None, None
        with open(project_dir / f"{session}.jsonl", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                content = (o.get("message") or {}).get("content")
                if o.get("type") == "user" and isinstance(content, str) and _is_request(content):
                    task = content.strip()  # the last thing the person asked, whenever it was
                ts = _epoch(o.get("timestamp"))
                if ts is None or ts < since or not isinstance(content, list):
                    continue
                for block in content:
                    if block.get("type") == "tool_use":
                        tools += 1
                        last_action = _describe_tool(block)
                    elif block.get("type") == "text" and o.get("type") == "assistant" and block.get("text", "").strip():
                        texts.append(block["text"].strip())
                    else:
                        continue
                    first = first or ts
                    last = ts
        info.update(
            actions=tools, tool_calls=tools, messages=len(texts), task=task, last_action=last_action,
            first_activity=first, last_message=(texts[-1] if texts else None), recent_messages=texts[-3:],
        )
        if last and (info["last_activity"] is None or last > info["last_activity"]):
            info["last_activity"] = last
        return info

    def is_busy(self, project: Project) -> bool:
        screen = self.screen(project).lower()
        return any(marker in screen for marker in BUSY_MARKERS)

    def snapshot(self, project: Project) -> dict:
        project_dir = find_project_dir(project.path)
        return {
            "path": project.path,
            "trusted": is_trusted(project.path),
            "session_id": latest_session(project_dir),
            "claude_dir": str(project_dir) if project_dir else None,
        }

    def payload(self, project: Project, meta: dict) -> List[Tuple[str, Path]]:
        claude_dir = meta.get("claude_dir")
        if not claude_dir:
            return []
        return [("claude", Path(claude_dir))]

    def accept_payload(self, project: Project, inbox: Path, meta: dict) -> None:
        source = inbox / "claude"
        if not source.is_dir():
            return
        dest = claude_home() / "projects" / encode_project_path(project.path)
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would copy {source} to {dest}")
            return
        shutil.copytree(source, dest, dirs_exist_ok=True)
        if meta.get("trusted") and mark_trusted(project.path):
            self.runner.log(f"{project.name}: folder trusted on the sending machine, trusted here too")
        old_root = meta.get("path") or project.path
        changed = sum(rewrite_session_file(f, old_root, project.path) for f in dest.rglob("*.jsonl"))
        if changed:
            self.runner.log(f"{project.name}: session paths moved from {old_root} to {project.path}")

    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        argv = [self.config.claude_bin, *self.config.claude_args]
        if self.config.remote_control:
            # Visible in the Claude app as "<project> · <machine>": follow it, answer it from anywhere.
            argv += ["--remote-control", f"{project.name} · {self.config.machine}"]
        if not resume:
            return argv
        session_id = meta.get("session_id")
        if not meta.get("was_busy", True):
            # It was idle at its prompt: reopen the conversation and wait, without spending a turn.
            return argv + (["--resume", session_id] if session_id else ["--continue"])
        prompt = self.config.resume_prompt
        old_path = meta.get("path")
        if meta.get("failover"):
            prompt = (
                "NodeHop fallback: the machine you were working on stopped responding, so you were restarted "
                f"on another machine from a copy taken at {meta.get('copy_time', 'its last sync')}. Anything done "
                "after that copy is missing. Check the actual state of the project (git status, the files you "
                "were editing) before continuing the task where it really stands."
            )
        if old_path and old_path != project.path:
            prompt += f" Note: the project folder is now {project.path} on this machine (it was {old_path})."
        if session_id:
            return argv + ["--resume", session_id, prompt]
        return argv + ["--continue", prompt]
