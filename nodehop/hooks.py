"""Sleep/wake hooks and the periodic pre-sync, per system.

Only the primary (the laptop) needs hooks: it hands work off when it goes to
sleep, takes it back when it wakes up, and pre-syncs every few minutes. The
always-on machine only needs an SSH server, NodeHop, tmux and the agent.

- macOS: SleepWatcher runs ~/.sleep and ~/.wakeup; a launchd agent pre-syncs.
- Linux: a systemd system-sleep script (installed with sudo once) runs
  on-sleep / on-wake as the user; a systemd user timer pre-syncs.
"""

from __future__ import annotations

import getpass
import os
import plistlib
import shlex
from pathlib import Path
from typing import List, Optional, Tuple

BEGIN = "# >>> nodehop >>>"
END = "# <<< nodehop <<<"


def upsert_block(path: Path, body: str) -> None:
    """Insert or replace NodeHop's block in a shell script, keeping the user's own lines."""
    block = f"{BEGIN}\n{body.rstrip()}\n{END}\n"
    text = path.read_text() if path.exists() else "#!/bin/sh\n"
    if BEGIN in text and END in text:
        head, rest = text.split(BEGIN, 1)
        _, tail = rest.split(END, 1)
        text = head + block + tail.lstrip("\n")
    else:
        if not text.endswith("\n"):
            text += "\n"
        text += block
    path.write_text(text)
    path.chmod(path.stat().st_mode | 0o755)


def launch_agent(label: str, argv: List[str], extra_path: List[str], interval: Optional[int]) -> bytes:
    home = str(Path.home())
    path = ":".join(p.replace("$HOME", home) for p in extra_path) + ":/usr/bin:/bin:/usr/sbin:/sbin"
    log = str(Path.home() / "Library" / "Logs" / f"{label}.log")
    plist = {
        "Label": label,
        "ProgramArguments": argv,
        "EnvironmentVariables": {"PATH": path},
        "RunAtLoad": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if interval:
        plist["StartInterval"] = interval
    else:
        plist["KeepAlive"] = True
    return plistlib.dumps(plist)


def systemd_units(nodehop_bin: str, extra_path: List[str], interval: int) -> Tuple[str, str]:
    home = str(Path.home())
    path = ":".join(p.replace("$HOME", home) for p in extra_path) + ":/usr/local/bin:/usr/bin:/bin"
    service = (
        "[Unit]\nDescription=NodeHop pre-sync (keeps the other machine warm)\n\n"
        f"[Service]\nType=oneshot\nEnvironment=PATH={path}\nExecStart={shlex.quote(nodehop_bin)} sync\n"
    )
    timer = (
        "[Unit]\nDescription=Run NodeHop pre-sync regularly\n\n"
        f"[Timer]\nOnBootSec=2min\nOnUnitActiveSec={interval}s\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return service, timer


def linux_sleep_script(nodehop_bin: str, extra_path: List[str], user: str) -> str:
    """systemd runs this as root with `pre` before sleep (and waits for it) and `post` after wake-up."""
    home = str(Path.home())
    path = ":".join(p.replace("$HOME", home) for p in extra_path) + ":/usr/local/bin:/usr/bin:/bin"
    run = f"runuser -u {shlex.quote(user)} -- env HOME={shlex.quote(home)} PATH={shlex.quote(path)} {shlex.quote(nodehop_bin)}"
    return (
        "#!/bin/sh\n"
        f"# Installed by NodeHop for {user}. Remove this file to disable.\n"
        'case "$1/$2" in\n'
        f"  pre/*) {run} on-sleep >/dev/null 2>&1 ;;\n"
        f"  post/*) ({run} on-wake >/dev/null 2>&1 &) ;;\n"
        "esac\n"
    )


def _lingering(user: str) -> bool:
    """Linux: does the user's systemd keep running with nobody logged in?"""
    import subprocess

    try:
        out = subprocess.run(["loginctl", "show-user", user, "-p", "Linger", "--value"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.strip() == "yes"


def install_watch(nodehop_bin: str, extra_path: List[str], system: str) -> Tuple[List[str], List[str]]:
    """Server: a background `nodehop watch` that takes over if the primary goes silent."""
    home = Path.home()
    if system == "macos":
        label = "dev.nodehop.watch"
        agents = home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True, exist_ok=True)
        plist_path = agents / f"{label}.plist"
        plist_path.write_bytes(launch_agent(label, [nodehop_bin, "watch"], extra_path, None))
        uid = os.getuid()
        return [str(plist_path)], [f"launchctl bootout gui/{uid}/{label} 2>/dev/null; launchctl bootstrap gui/{uid} {plist_path}"]
    if system == "linux":
        units = home / ".config" / "systemd" / "user"
        units.mkdir(parents=True, exist_ok=True)
        path = ":".join(p.replace("$HOME", str(home)) for p in extra_path) + ":/usr/local/bin:/usr/bin:/bin"
        (units / "nodehop-watch.service").write_text(
            "[Unit]\nDescription=NodeHop fallback watcher\n\n"
            f"[Service]\nEnvironment=PATH={path}\nExecStart={shlex.quote(nodehop_bin)} watch\nRestart=always\nRestartSec=30\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        todo = ["systemctl --user daemon-reload && systemctl --user enable --now nodehop-watch.service"]
        if not _lingering(getpass.getuser()):
            todo.append(f"sudo loginctl enable-linger {getpass.getuser()}   # keep it running with nobody logged in")
        return [str(units / "nodehop-watch.service")], todo
    raise RuntimeError("background services exist for macOS and Linux only")


def install(
    nodehop_bin: str,
    is_primary: bool,
    extra_path: List[str],
    sync_interval: int = 30,
    system: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """Write the hook files and return the commands the user still has to run (they may need sudo)."""
    from nodehop.system import os_name, sleep_hook_path

    system = system or os_name()
    home = Path.home()
    if not is_primary:
        return install_watch(nodehop_bin, extra_path, system)
    exe = shlex.quote(nodehop_bin)
    written: List[str] = []
    todo: List[str] = []
    if system == "macos":
        upsert_block(home / ".sleep", f"{exe} on-sleep >/dev/null 2>&1")
        upsert_block(home / ".wakeup", f"{exe} on-wake >/dev/null 2>&1 &")
        written += [str(home / ".sleep"), str(home / ".wakeup")]
        label = "dev.nodehop.sync"
        agents = home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True, exist_ok=True)
        plist_path = agents / f"{label}.plist"
        plist_path.write_bytes(launch_agent(label, [nodehop_bin, "sync"], extra_path, sync_interval))
        written.append(str(plist_path))
        uid = os.getuid()
        todo += [
            "brew install sleepwatcher && brew services start sleepwatcher",
            f"launchctl bootout gui/{uid}/{label} 2>/dev/null; launchctl bootstrap gui/{uid} {plist_path}",
        ]
    elif system == "linux":
        units = home / ".config" / "systemd" / "user"
        units.mkdir(parents=True, exist_ok=True)
        service, timer = systemd_units(nodehop_bin, extra_path, sync_interval)
        (units / "nodehop-sync.service").write_text(service)
        (units / "nodehop-sync.timer").write_text(timer)
        written += [str(units / "nodehop-sync.service"), str(units / "nodehop-sync.timer")]
        script = home / ".config" / "nodehop" / "system-sleep-hook"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(linux_sleep_script(nodehop_bin, extra_path, getpass.getuser()))
        script.chmod(0o755)
        written.append(str(script))
        todo += [
            "systemctl --user daemon-reload && systemctl --user enable --now nodehop-sync.timer",
            f"sudo install -m 755 {shlex.quote(str(script))} {sleep_hook_path()}",
        ]
    else:
        raise RuntimeError("sleep hooks exist for macOS and Linux only; use `nodehop handoff` / `nodehop pull` by hand")
    return written, todo


def apply(todo: List[str], runner) -> Tuple[List[dict], List[str]]:
    """Run the follow-up commands that need no administrator; return (ran, left for the person)."""
    ran: List[dict] = []
    left: List[str] = []
    for command in todo:
        if command.lstrip().startswith("sudo "):
            left.append(command)
            continue
        result = runner.run(["sh", "-c", command.split("   #")[0]], check=False, timeout=900)
        ran.append({"command": command, "ok": result.returncode == 0,
                    "output": (result.stderr or result.stdout or "").strip()[-300:]})
    return ran, left
