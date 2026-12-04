"""`nodehop doctor`: everything a machine needs, checked one by one.

Built for agents as much as people: `--json` gives a stable list of checks,
each with a status (ok / warn / fail), what was found, and how to fix it.
"""

from __future__ import annotations

import getpass
import os
import shutil
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional

from nodehop import pairing, system
from nodehop.config import Config, ConfigError
from nodehop.runner import Runner
from nodehop.transport import SSHTransport

OK, WARN, FAIL = "ok", "warn", "fail"

# What a non-interactive SSH shell or launchd sees, before NodeHop adds extra_path.
SYSTEM_PATH = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]

TOOL_FIXES = {
    "ssh": "macOS: built in; Linux: `sudo apt install -y openssh-client`",
    "rsync": "macOS: built in; Linux: `sudo apt install -y rsync` (or dnf/pacman)",
    "tmux": "macOS: `brew install tmux`; Linux: `sudo apt install -y tmux` (or dnf/pacman)",
    "claude": "install Claude Code (https://claude.com/claude-code) and log in once with `claude`",
    "codex": "install Codex (https://developers.openai.com/codex/cli) and sign in with `codex login`",
    "nodehop": "install NodeHop where SSH can find it: `pipx install <path-to-repo>` (lands in ~/.local/bin), or `nodehop deploy` from the primary",
}


def check(id: str, status: str, detail: str, fix: str = "") -> Dict[str, str]:
    return {"id": id, "status": status, "detail": detail, "fix": fix}


def search_path(cfg: Optional[Config]) -> str:
    extra = cfg.extra_path if cfg else []
    home = str(Path.home())
    return ":".join([p.replace("$HOME", home) for p in extra] + SYSTEM_PATH)


def run_checks(
    cfg: Optional[Config],
    runner: Runner,
    probe: Optional[Callable[[str], bool]] = None,
    peers: bool = True,
) -> List[Dict[str, str]]:
    probe = probe or pairing.tcp_open
    out: List[Dict[str, str]] = []

    ok_py = sys.version_info >= (3, 9)
    out.append(check("python", OK if ok_py else FAIL, sys.version.split()[0], "" if ok_py else "Python 3.9+ is required"))

    if cfg is None:
        out.append(check("config", FAIL, f"no config at {Config.path()}", "run `nodehop setup --name <this machine>`"))
    else:
        role = "primary" if cfg.primary == cfg.machine else f"secondary (primary: {cfg.primary or 'not paired yet'})"
        out.append(check("config", OK, f"machine '{cfg.machine}', {role}"))

    path = search_path(cfg)
    for tool in ("ssh", "rsync", "tmux", "nodehop"):
        found = shutil.which(tool, path=path)
        status = OK if found else FAIL
        detail = found or "not found on the PATH that SSH sessions and background jobs use"
        out.append(check(f"tool:{tool}", status, detail, "" if found else TOOL_FIXES[tool]))

    # Agents: needed only if a project here uses them; at least one must be installed.
    used = {p.module for p in cfg.projects.values()} if cfg else set()
    agents = {"claude": "claude-code", "codex": "codex"}
    found_any = False
    for tool, module in agents.items():
        found = shutil.which(getattr(cfg, f"{tool}_bin", tool) if cfg else tool, path=path)
        found_any = found_any or bool(found)
        if found:
            out.append(check(f"tool:{tool}", OK, found))
        elif module in used:
            out.append(check(f"tool:{tool}", FAIL, f"a project here uses {tool}, which is not installed", TOOL_FIXES[tool]))
    if not found_any:
        out.append(check("agent", FAIL, "no agent installed (Claude Code or Codex)", TOOL_FIXES["claude"] + "; or " + TOOL_FIXES["codex"]))

    if shutil.which("codex", path=path):
        from nodehop.modules.codex import codex_home

        signed = (codex_home() / "auth.json").exists()
        out.append(check("codex-login", OK if signed else FAIL,
                         "Codex is signed in" if signed else "Codex is not signed in here",
                         "" if signed else "run `codex login` on this machine (on a headless server, over SSH, then open the link it prints)"))

    if shutil.which("claude", path=path):
        done = claude_first_run_done()
        out.append(
            check(
                "claude-first-run",
                OK if done else FAIL,
                "Claude Code has been opened here once" if done
                else "Claude Code was never opened here: a resumed agent would wait on its welcome screens",
                "" if done else "run `claude` once on this machine (over SSH is fine), answer its first questions "
                "(theme, sign-in…), then quit with /exit",
            )
        )

    if cfg is not None:
        key = cfg.ssh_key_path()
        out.append(
            check("ssh-key", OK if key.exists() else FAIL, str(key), "" if key.exists() else "run `nodehop setup`")
        )

    is_primary = cfg is not None and cfg.primary == cfg.machine
    login = probe("127.0.0.1")
    if login:
        out.append(check("ssh-server", OK, "SSH server answers on port 22"))
    elif is_primary:
        out.append(check("ssh-server", OK, "off, and not needed: the primary only makes outgoing connections"))
    else:
        out.append(
            check(
                "ssh-server",
                FAIL,
                "SSH server is off: the primary cannot hand work over to this machine",
                system.ssh_server_fix(),
            )
        )

    if cfg is None:
        return out

    if not cfg.peers:
        out.append(check("peers", FAIL, "no paired machine", "from the primary: `nodehop deploy user@host`"))
    for name, peer in cfg.peers.items():
        if not is_primary:
            # The always-on machine must accept the primary; it never connects to it.
            authorized = pairing.is_authorized(name)
            out.append(
                check(
                    f"peer:{name}:authorized",
                    OK if authorized else WARN,
                    f"{name} may log in here" if authorized
                    else f"{name}'s NodeHop key is not in ~/.ssh/authorized_keys (fine with Tailscale SSH or another key)",
                    "" if authorized else f"from {name}: `nodehop deploy` again, or `nodehop pair <token of {name}>` here",
                )
            )
            continue
        if not peers:
            continue
        transport = SSHTransport(peer, runner, cfg.extra_path, ssh_key=cfg.ssh_key_path())
        result = transport.nodehop("ping", check=False, timeout=20, mutating=False)
        reached = result.returncode == 0
        detail = (result.stdout or result.stderr or "").strip().splitlines()
        out.append(
            check(
                f"peer:{name}:reachable",
                OK if reached else FAIL,
                f"{peer.destination}: " + (detail[-1] if detail else f"exit {result.returncode}"),
                "" if reached else f"is {name} on and connected? Otherwise on {name}: SSH server on, NodeHop "
                f"installed; or run `nodehop deploy {peer.destination}` again from here",
            )
        )

    for name, project in cfg.projects.items():
        exists = Path(project.path).is_dir()
        out.append(
            check(
                f"project:{name}",
                OK if exists else WARN,
                project.path if exists else f"{project.path} does not exist here yet (created on first handoff)",
            )
        )

    home = Path.home()
    os_name = system.os_name()
    if is_primary and os_name == "macos":
        sw = shutil.which("sleepwatcher", path=path + ":/opt/homebrew/sbin:/usr/local/sbin:/opt/homebrew/opt/sleepwatcher/sbin")
        hooked = (home / ".sleep").exists() and "nodehop" in (home / ".sleep").read_text()
        out.append(
            check(
                "lid-hooks",
                OK if (sw and hooked) else WARN,
                "SleepWatcher calls nodehop on sleep and wake" if (sw and hooked) else "closing the lid does not hand off yet",
                "" if (sw and hooked) else "`brew install sleepwatcher`, then `nodehop install-hooks` and run what it prints",
            )
        )
        plist = home / "Library" / "LaunchAgents" / "dev.nodehop.sync.plist"
        out.append(
            check(
                "pre-sync",
                OK if plist.exists() else WARN,
                "launchd pre-sync installed" if plist.exists() else "no pre-sync: handoffs at sleep copy everything",
                "" if plist.exists() else "`nodehop install-hooks`, then run what it prints",
            )
        )
    elif is_primary and os_name == "linux":
        hooked = system.sleep_hook_path().exists()
        out.append(
            check(
                "lid-hooks",
                OK if hooked else WARN,
                f"{system.sleep_hook_path()} installed" if hooked else "suspend does not hand off yet",
                "" if hooked else "`nodehop install-hooks`, then run what it prints (one sudo command)",
            )
        )
        timer = home / ".config" / "systemd" / "user" / "nodehop-sync.timer"
        out.append(
            check(
                "pre-sync",
                OK if timer.exists() else WARN,
                "systemd user timer installed" if timer.exists() else "no pre-sync: handoffs at sleep copy everything",
                "" if timer.exists() else "`nodehop install-hooks`, then run what it prints",
            )
        )
    if not is_primary and os_name in ("macos", "linux"):
        unit = (home / "Library" / "LaunchAgents" / "dev.nodehop.watch.plist") if os_name == "macos" \
            else (home / ".config" / "systemd" / "user" / "nodehop-watch.service")
        on = unit.exists() and cfg.failover_minutes > 0
        out.append(
            check(
                "fallback",
                OK if on else WARN,
                f"takes over after {cfg.failover_minutes} min of silence from the primary" if on
                else "if the primary dies without going to sleep, its work is not resumed here",
                "" if on else "`nodehop install-hooks` here, then run what it prints",
            )
        )
    if not is_primary and os_name == "macos":
        gui = runner.run(["launchctl", "print", f"gui/{os.getuid()}"], check=False, mutating=False).returncode == 0
        out.append(
            check(
                "gui-session",
                OK if gui else FAIL,
                "a graphical session is open: agents run there and can read the keychain (Claude Code login)"
                if gui else "nobody is logged in on the screen: agents started over SSH cannot read the keychain "
                "and Claude Code reports 'Not logged in'",
                "" if gui else "log in once on this Mac (Screen Sharing works), and turn on automatic login: "
                "System Settings > Users & Groups > Automatically log in as (FileVault must be off)",
            )
        )
    elif not is_primary and os_name == "linux":
        linger = runner.run(["loginctl", "show-user", getpass.getuser(), "-p", "Linger", "--value"], check=False, mutating=False)
        on = linger.stdout.strip() == "yes"
        out.append(
            check(
                "linger",
                OK if on else WARN,
                "agents survive when no one is logged in" if on else "agents may be stopped when the last SSH session closes",
                "" if on else f"`sudo loginctl enable-linger {getpass.getuser()}`",
            )
        )
    return out


def claude_first_run_done() -> bool:
    """Claude Code records the end of its first-run screens in ~/.claude.json (not a public API)."""
    import json
    import os

    env = os.environ.get("CLAUDE_CONFIG_DIR")
    settings = Path(env) / ".claude.json" if env else Path.home() / ".claude.json"
    try:
        return bool(json.loads(settings.read_text()).get("hasCompletedOnboarding"))
    except (OSError, ValueError):
        return False


def load_config() -> Optional[Config]:
    try:
        return Config.load()
    except ConfigError:
        return None


def summary(checks: List[Dict[str, str]]) -> str:
    marks = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    lines = []
    for c in checks:
        lines.append(f"[{marks[c['status']]}] {c['id']}: {c['detail']}")
        if c["fix"] and c["status"] != OK:
            lines.append(f"       fix: {c['fix']}")
    return "\n".join(lines)


def healthy(checks: List[Dict[str, str]]) -> bool:
    return all(c["status"] != FAIL for c in checks)
