"""`nodehop uninstall`: remove everything NodeHop added, and nothing else.

Removed: NodeHop's agents' tmux server (their conversations are saved and can be
resumed with the agent itself), background jobs (launchd / systemd), its lines
in ~/.sleep and ~/.wakeup, NodeHop.app, the keys it authorized in
~/.ssh/authorized_keys, its own SSH key, its folder (~/.config/nodehop: config,
state, backups, logs) and, last, the nodehop program itself.

Kept: your projects, your agents (Claude Code, Codex) and their conversations,
SleepWatcher, tmux and anything you installed yourself.

With --everywhere (from the primary), each paired machine is uninstalled first,
while NodeHop's key still opens it.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable, List, Optional

from nodehop import pairing
from nodehop.config import Config, home_dir
from nodehop.hooks import BEGIN, END
from nodehop.modules.base import TMUX_SOCKET
from nodehop.runner import Runner
from nodehop.system import os_name, sleep_hook_path
from nodehop.transport import SSHTransport

LABELS = ("dev.nodehop.sync", "dev.nodehop.watch", "dev.nodehop.tmux")
UNITS = ("nodehop-sync.timer", "nodehop-sync.service", "nodehop-watch.service")


def remove_block(path: Path) -> bool:
    """Take NodeHop's block out of a shell script, keeping the person's own lines.

    A script that held nothing else (NodeHop created it) is deleted.
    """
    if not path.exists():
        return False
    text = path.read_text()
    if BEGIN not in text or END not in text:
        return False
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    remainder = head + tail.lstrip("\n")
    if remainder.strip() in ("", "#!/bin/sh"):
        path.unlink()
    else:
        path.write_text(remainder)
    return True


def _uninstall_with_this_version(transport: SSHTransport):
    from nodehop.deploy import make_bundle

    bundle = make_bundle()
    try:
        transport.push_dir(bundle, ".cache/nodehop-uninstall", delete=True)
    finally:
        shutil.rmtree(bundle, ignore_errors=True)
    script = ('cd "$HOME/.cache/nodehop-uninstall" && python3 -m nodehop uninstall --yes --json; '
              'code=$?; cd / && rm -rf "$HOME/.cache/nodehop-uninstall"; exit $code')
    return transport.remote(["sh", "-c", script], check=False, timeout=300)


def uninstall(runner: Runner, cfg: Optional[Config], everywhere: bool = False, keep_key: bool = False,
              system: Optional[str] = None, say: Optional[Callable[[str], None]] = None) -> dict:
    system = system or os_name()
    say = say or runner.log
    home = Path.home()
    done: List[str] = []
    left: List[str] = []
    dry = runner.dry_run

    def rm(path: Path, what: str) -> None:
        if not path.exists() and not path.is_symlink():
            return
        if not dry:
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        done.append(f"removed {what}: {path}")

    # 1. the other machines first, while our key still opens them -------------------
    if everywhere and cfg is not None:
        for name, peer in cfg.peers.items():
            transport = SSHTransport(peer, runner, cfg.extra_path, ssh_key=cfg.ssh_key_path())
            say(f"Uninstalling NodeHop on {name}…")
            result = transport.nodehop("uninstall", "--yes", "--json", check=False, timeout=300)
            if result.returncode != 0 and transport.remote(["true"], check=False, mutating=False).returncode == 0:
                # Reachable, but its NodeHop predates `uninstall`: send this version and run it from there.
                result = _uninstall_with_this_version(transport)
            if result.returncode == 0:
                done.append(f"uninstalled on {name}")
            else:
                why = (result.stderr or result.stdout or "").strip().splitlines()
                left.append(f"on {name}: nodehop uninstall  ({why[-1] if why else 'could not reach it now'})")

    # 2. agents and background jobs ---------------------------------------------------------
    runner.run(["tmux", "-L", TMUX_SOCKET, "kill-server"], check=False)
    done.append("stopped NodeHop's tmux server (conversations are saved)")
    if system == "macos":
        uid = os.getuid()
        for label in LABELS:
            runner.run(["launchctl", "bootout", f"gui/{uid}/{label}"], check=False)
            rm(home / "Library" / "LaunchAgents" / f"{label}.plist", "launchd job")
        for script in (home / ".sleep", home / ".wakeup"):
            if not dry and remove_block(script):
                done.append(f"removed NodeHop's lines from {script}")
        rm(home / "Applications" / "NodeHop.app", "app")
        if shutil.which("sleepwatcher") or Path("/opt/homebrew/sbin/sleepwatcher").exists():
            left.append("brew services stop sleepwatcher && brew uninstall sleepwatcher   # if nothing else uses it")
    elif system == "linux":
        runner.run(["systemctl", "--user", "disable", "--now", *UNITS], check=False)
        for unit in UNITS:
            rm(home / ".config" / "systemd" / "user" / unit, "systemd unit")
        runner.run(["systemctl", "--user", "daemon-reload"], check=False)
        if sleep_hook_path().exists():
            left.append(f"sudo rm {sleep_hook_path()}")

    # 3. keys --------------------------------------------------------------------------------
    auth = pairing.authorized_keys_path()
    if auth.exists():
        lines = auth.read_text().splitlines()
        kept = [l for l in lines if f" {pairing.KEY_TAG}" not in l]
        if len(kept) != len(lines):
            if not dry:
                auth.write_text("\n".join(kept) + ("\n" if kept else ""))
            done.append(f"removed {len(lines) - len(kept)} NodeHop key(s) from {auth}")
    if not keep_key:
        key = cfg.ssh_key_path() if cfg else home / ".ssh" / "nodehop_ed25519"
        rm(key, "NodeHop's SSH key")
        rm(Path(str(key) + ".pub"), "NodeHop's SSH key")

    # 4. NodeHop's folder, then the program ------------------------------------------------------
    rm(home_dir(), "config, state, backups and logs")
    src = home / ".local" / "share" / "nodehop-src"
    if shutil.which("pipx") and not dry:
        if runner.run(["pipx", "uninstall", "nodehop"], check=False).returncode == 0:
            done.append("removed the nodehop program (pipx)")
    wrapper = home / ".local" / "bin" / "nodehop"
    if wrapper.exists() and not wrapper.is_symlink() and "nodehop-src" in wrapper.read_text(errors="ignore"):
        rm(wrapper, "nodehop launcher")
    rm(src, "NodeHop's copy of its source")
    return {"done": done, "left": left}
