"""OpenAI Codex CLI module.

Codex keeps each conversation as a "rollout" file,
~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<uuid>.jsonl, whose first line
(`session_meta`) records the working directory. Unlike Claude Code, sessions
are filed by date, not by project: NodeHop picks this project's files by their
`cwd`, sends only those, and puts them in the same dated place on the other
machine, with every `cwd` rewritten to the local path. `codex resume <id>`
finds a copied rollout even on a machine that never saw it (checked against a
fresh CODEX_HOME). Folder trust lives in ~/.codex/config.toml.

Like Claude Code's files, this layout is Codex's own and may change.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from nodehop.config import Project, home_dir
from nodehop.modules.base import Module
from nodehop.modules.claude_code import _epoch, rewrite_session_file

# What Codex's terminal shows while it works or waits on an approval.
BUSY_MARKERS = ("esc to interrupt", "allow command", "approve", "would you like to run")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _meta(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            first = json.loads(fh.readline() or "{}")
    except (OSError, ValueError):
        return {}
    return first.get("payload") or {} if first.get("type") == "session_meta" else {}


def session_files(project_path: str, home: Optional[Path] = None) -> List[Path]:
    """This project's rollout files, oldest first."""
    root = (home or codex_home()) / "sessions"
    if not root.is_dir():
        return []
    wanted = os.path.normpath(project_path)
    found = [f for f in root.rglob("rollout-*.jsonl")
             if os.path.normpath(_meta(f).get("cwd") or "") == wanted]
    return sorted(found, key=lambda f: f.stat().st_mtime)


def config_toml() -> Path:
    return codex_home() / "config.toml"


def _toml_key(path: str) -> str:
    return '[projects."' + path.replace("\\", "\\\\").replace('"', '\\"') + '"]'


def is_trusted(project_path: str) -> bool:
    try:
        text = config_toml().read_text()
    except OSError:
        return False
    head = _toml_key(project_path)
    if head not in text:
        return False
    block = text.split(head, 1)[1].split("\n[", 1)[0]
    return 'trust_level = "trusted"' in block


def mark_trusted(project_path: str) -> bool:
    if is_trusted(project_path):
        return False
    path = config_toml()
    text = path.read_text() if path.exists() else ""
    if _toml_key(project_path) in text:  # present but not trusted: leave the person's choice alone
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + ("" if text.endswith("\n") or not text else "\n")
                    + f'\n{_toml_key(project_path)}\ntrust_level = "trusted"\n')
    return True


def _texts(content) -> Iterable[str]:
    for block in content or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            yield block["text"]


class CodexModule(Module):
    name = "codex"

    # ---- what travels ---------------------------------------------------------------
    def stage(self, project: Project) -> Path:
        return home_dir() / "outbox" / project.name / "codex"

    def snapshot(self, project: Project) -> dict:
        files = session_files(project.path)
        meta = {"path": project.path, "trusted": is_trusted(project.path),
                "session_id": _meta(files[-1]).get("id") if files else None, "codex_stage": None}
        if files and not self.runner.dry_run:
            stage = self.stage(project)
            shutil.rmtree(stage, ignore_errors=True)
            root = codex_home() / "sessions"
            for f in files:  # only this project's conversations leave the machine
                dest = stage / f.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
            meta["codex_stage"] = str(stage)
        return meta

    def payload(self, project: Project, meta: dict) -> List[Tuple[str, Path]]:
        stage = meta.get("codex_stage")
        return [("codex", Path(stage))] if stage else []

    def accept_payload(self, project: Project, inbox: Path, meta: dict) -> None:
        source = inbox / "codex"
        if not source.is_dir():
            return
        if self.runner.dry_run:
            self.runner.log(f"[dry-run] would place {source} under {codex_home() / 'sessions'}")
            return
        old_root = meta.get("path") or project.path
        root = codex_home() / "sessions"
        changed = 0
        for f in source.rglob("rollout-*.jsonl"):
            dest = root / f.relative_to(source)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            changed += rewrite_session_file(dest, old_root, project.path)
        if meta.get("trusted") and mark_trusted(project.path):
            self.runner.log(f"{project.name}: folder trusted on the sending machine, trusted here too")
        if changed:
            self.runner.log(f"{project.name}: session paths moved from {old_root} to {project.path}")

    # ---- running it -------------------------------------------------------------------
    def command(self, project: Project, meta: dict, resume: bool) -> List[str]:
        argv = [self.config.codex_bin]
        if not resume:
            return argv + list(self.config.codex_args)
        session_id = meta.get("session_id")
        if not session_id:
            return argv + list(self.config.codex_args)
        argv += ["resume", *self.config.codex_args, session_id]
        if not meta.get("was_busy", True):
            return argv  # idle: reopen the conversation, no turn spent
        prompt = self.config.resume_prompt
        if meta.get("failover"):
            prompt = ("NodeHop fallback: the machine you were working on stopped responding, so you were restarted "
                      f"on another machine from a copy taken at {meta.get('copy_time', 'its last sync')}. Anything "
                      "done after that copy is missing. Check the actual state of the project before continuing.")
        old_path = meta.get("path")
        if old_path and old_path != project.path:
            prompt += f" Note: the project folder is now {project.path} on this machine (it was {old_path})."
        return argv + [prompt]

    def is_busy(self, project: Project) -> bool:
        screen = self.screen(project).lower()
        return any(marker in screen for marker in BUSY_MARKERS)

    def progress(self, project: Project, since: float) -> dict:
        info = super().progress(project, since)
        files = session_files(project.path)
        if not files:
            return info
        tools, texts, first, last, task, last_action = 0, [], None, None, None, None
        with open(files[-1], encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                p = o.get("payload") or {}
                if o.get("type") != "response_item":
                    continue
                kind = p.get("type")
                if kind == "message" and p.get("role") == "user":
                    for t in _texts(p.get("content")):
                        if t.strip() and not t.lstrip().startswith(("<", "NodeHop")):
                            task = t.strip()
                ts = _epoch(o.get("timestamp"))
                if ts is None or ts < since:
                    continue
                if kind in ("function_call", "custom_tool_call", "local_shell_call"):
                    tools += 1
                    raw = p.get("arguments") or p.get("input") or ""
                    try:
                        args = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
                    except ValueError:
                        args = {}
                    cmd = args.get("command") if isinstance(args, dict) else None
                    if isinstance(cmd, list):
                        cmd = " ".join(str(c) for c in cmd)
                    last_action = " ".join(str(cmd or raw or p.get("name", "tool")).split())[:120]
                elif kind == "message" and p.get("role") == "assistant":
                    texts += [t.strip() for t in _texts(p.get("content")) if t.strip()]
                else:
                    continue
                first = first or ts
                last = ts
        info.update(actions=tools, tool_calls=tools, messages=len(texts), task=task, last_action=last_action,
                    first_activity=first, last_message=(texts[-1] if texts else None))
        if last and (info["last_activity"] is None or last > info["last_activity"]):
            info["last_activity"] = last
        return info
