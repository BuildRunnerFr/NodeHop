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
DEFAULT_EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "$HOME/.local/bin", "/home/linuxbrew/.linuxbrew/bin"]

# Dedicated key, so pairing never touches the user's own SSH keys.
DEFAULT_SSH_KEY = "~/.ssh/nodehop_ed25519"


def home_dir() -> Path:
    """Where NodeHop keeps its config, state, lock and log."""
    env = os.environ.get("NODEHOP_HOME")
    if env:
        return Path(env)
    return Path.home() / ".config" / "nodehop"


class ConfigError(Exception):
    pass


def session_key(name: str) -> str:
    """The part of a project's name tmux keeps in a session name: it turns "." and ":" into "_"
    when it creates a session, and reads them as window/pane separators in a target."""
    return name.replace(".", "_").replace(":", "_")


def check_project_name(name: str) -> str:
    """A project's name is also a folder name (inbox, backups) and an argument on the other machine."""
    if (not name or name in (".", "..") or name.startswith("-")
            or any(c in "/\\" or ord(c) < 32 for c in name)):
        raise ConfigError(f"'{name}' cannot be a project name: pass --name with a plain one (letters, digits, - _ .)")
    return name


@dataclass
class Peer:
    name: str
    host: str
    user: Optional[str] = None
    nodehop_bin: str = "nodehop"
    port: Optional[int] = None  # SSH port, when not 22

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host


@dataclass
class Project:
    name: str
    path: str
    module: str = "claude-code"
    # Only active projects are pre-synced, handed off at sleep and covered by the fallback
    # (`nodehop on` / `nodehop off`).
    active: bool = True
    # module "command": the shell command to run (a training script, a build…)
    command: Optional[str] = None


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
    codex_bin: str = "codex"
    codex_args: List[str] = field(default_factory=list)
    extra_path: List[str] = field(default_factory=lambda: list(DEFAULT_EXTRA_PATH))
    # Where projects received from another machine land. None = mirror the
    # sender's path relative to its home folder (~/repos/app -> ~/repos/app),
    # falling back to ~/NodeHop/<project> for paths outside home.
    workspace: Optional[str] = None
    # Primary: a copy of each active project goes to the server this often (seconds);
    # in between, `nodehop sync` (every 30 s) only sends a heartbeat.
    presync_seconds: int = 300
    # Primary: macOS gives the sleep hook about 30 s. Past this budget the transfer
    # stops and the server resumes from the last complete pre-sync copy instead.
    sleep_budget_seconds: float = 22
    # Primary: heartbeat period while a long copy runs (the sync itself runs every 30 s).
    beat_seconds: float = 30
    # How a resumed agent may act with nobody there: "auto" (Claude Code's auto mode decides
    # permission prompts by itself), "acceptEdits", or "default" (ask as usual). None = not
    # chosen yet. `nodehop config set unattended …` translates it into each agent's flags.
    unattended: Optional[str] = None
    # Claude Code: start NodeHop's sessions with Remote Control, so a resumed agent can be
    # followed and answered from the Claude app (desktop, web, phone).
    remote_control: bool = False
    # Versions set aside after a fallback or a conflict, kept per project (oldest removed).
    backups_keep: int = 5
    # Server side: take over work the primary was doing when it has not been heard of
    # for this long (heartbeats every 30 s). 0 turns the fallback off.
    failover_minutes: float = 2
    ssh_key: str = DEFAULT_SSH_KEY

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

    def add_project(self, name: str, path: str, module: str = "claude-code") -> Project:
        """Register a folder under `name`, refusing to take the name of another folder's project."""
        check_project_name(name)
        known = self.projects.get(name)
        if known is not None and os.path.normpath(known.path) != os.path.normpath(path):
            raise ConfigError(f"a project named '{name}' already exists ({known.path}): "
                              f"pass --name to give {path} another name")
        for other in self.projects:
            if other != name and session_key(other) == session_key(name):
                raise ConfigError(f"'{name}' is too close to the project '{other}' (same tmux session name): "
                                  f"pass --name to give {path} another name")
        self.projects[name] = Project(name=name, path=path, module=module)
        return self.projects[name]

    def ssh_key_path(self) -> Path:
        return Path(os.path.expanduser(self.ssh_key))

    def local_path_for(self, name: str, origin_path: str, origin_home: Optional[str]) -> str:
        """Where a project coming from another machine should live on this one."""
        if name in self.projects:
            return self.projects[name].path
        home = Path.home()
        if self.workspace:
            return str(Path(os.path.expanduser(self.workspace)) / name)
        if origin_home:
            try:
                rel = Path(origin_path).relative_to(origin_home)
            except ValueError:
                rel = None
            if rel is not None and rel.parts:
                return str(home / rel)
        return str(home / "NodeHop" / name)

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
