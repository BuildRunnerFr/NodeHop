"""macOS integration: SleepWatcher scripts for the lid, launchd agents for sync/watch."""

from __future__ import annotations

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


def install(nodehop_bin: str, is_primary: bool, extra_path: List[str], sync_interval: int = 300) -> Tuple[List[str], List[str]]:
    """Write the hook files and return the commands the user still has to run."""
    home = Path.home()
    exe = shlex.quote(nodehop_bin)
    written = []
    if is_primary:
        upsert_block(home / ".sleep", f"{exe} on-sleep >/dev/null 2>&1")
        upsert_block(home / ".wakeup", f"{exe} on-wake >/dev/null 2>&1 &")
        written += [str(home / ".sleep"), str(home / ".wakeup")]
        label, argv, interval = "dev.nodehop.sync", [nodehop_bin, "sync"], sync_interval
    else:
        label, argv, interval = "dev.nodehop.watch", [nodehop_bin, "watch"], None

    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist_path = agents / f"{label}.plist"
    plist_path.write_bytes(launch_agent(label, argv, extra_path, interval))
    written.append(str(plist_path))

    uid = os.getuid()
    todo = [f"launchctl bootout gui/{uid}/{label} 2>/dev/null; launchctl bootstrap gui/{uid} {plist_path}"]
    if is_primary:
        todo.insert(0, "brew install sleepwatcher && brew services start sleepwatcher")
    return written, todo
