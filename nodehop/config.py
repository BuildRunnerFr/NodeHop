"""Per-machine configuration, stored as JSON in ~/.config/nodehop/config.json."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

DEFAULT_EXCLUDES = [
    ".DS_Store",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
]

DEFAULT_RESUME_PROMPT = (
    "NodeHop handoff: you were moved to another machine while working. "
    "Check the current state of the project (git status, last files you touched), "
    "then carry on with the task exactly where you left off."
)

# Non-interactive SSH shells on macOS usually miss Homebrew and ~/.local/bin.
DEFAULT_EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "$HOME/.local/bin"]


def home_dir() -> Path:
    """Where NodeHop keeps its config, state, lock and log."""
    env = os.environ.get("NODEHOP_HOME")
    if env:
        return Path(env)
    return Path.home() / ".config" / "nodehop"


class ConfigError(Exception):
    pass


@dataclass
class Peer:
    name: str
    host: str
    user: Optional[str] = None
    nodehop_bin: str = "nodehop"

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host


@dataclass
class Project:
    name: str
    path: str
    module: str = "claude-code"


@dataclass
class Config:
    machine: str
    primary: str
    peers: Dict[str, Peer] = field(default_factory=dict)
    projects: Dict[str, Project] = field(default_factory=dict)
    default_target: Optional[str] = None
    excludes: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    poll_seconds: int = 30
    confirm_polls: int = 2
    resume_prompt: str = DEFAULT_RESUME_PROMPT
    claude_bin: str = "claude"
    claude_args: List[str] = field(default_factory=list)
    extra_path: List[str] = field(default_factory=lambda: list(DEFAULT_EXTRA_PATH))

    # ---- lookups -------------------------------------------------------
    def peer(self, name: str) -> Peer:
        if name not in self.peers:
            known = ", ".join(sorted(self.peers)) or "none"
            raise ConfigError(f"unknown machine '{name}' (known peers: {known})")
        return self.peers[name]

    def project(self, name: str) -> Project:
        if name not in self.projects:
            known = ", ".join(sorted(self.projects)) or "none"
            raise ConfigError(f"unknown project '{name}' (known projects: {known})")
        return self.projects[name]

    def target(self, explicit: Optional[str] = None) -> str:
        name = explicit or self.default_target
        if not name:
            if len(self.peers) == 1:
                name = next(iter(self.peers))
            else:
                raise ConfigError("no target machine: pass --to or set one with `nodehop peer add --default`")
        self.peer(name)
        return name

    # ---- persistence ---------------------------------------------------
    @staticmethod
    def path() -> Path:
        return home_dir() / "config.json"

    @classmethod
    def load(cls) -> "Config":
        p = cls.path()
        if not p.exists():
            raise ConfigError(f"no config at {p}: run `nodehop init` first")
        raw = json.loads(p.read_text())
        raw["peers"] = {k: Peer(name=k, **v) for k, v in raw.get("peers", {}).items()}
        raw["projects"] = {k: Project(name=k, **v) for k, v in raw.get("projects", {}).items()}
        return cls(**raw)

    def to_dict(self) -> dict:
        data = asdict(self)
        for group in ("peers", "projects"):
            for item in data[group].values():
                item.pop("name", None)
        return data

    def save(self) -> Path:
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n")
        tmp.replace(p)
        return p
