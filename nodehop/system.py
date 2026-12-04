"""What differs between macOS and Linux: how to turn the SSH server on, sleep hooks, keeping agents alive."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def os_name() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def ssh_server_fix() -> str:
    """How to turn the SSH server on, including on a machine with no screen."""
    if os_name() == "macos":
        return (
            "turn on System Settings > General > Sharing > Remote Login; on a Mac with no screen, from an "
            "admin account (Screen Sharing or a terminal): `sudo systemsetup -setremotelogin on` "
            "(macOS may require Full Disk Access for the terminal) — an agent cannot do it without sudo"
        )
    if os_name() == "linux":
        return (
            "install and start the SSH server: `sudo apt install -y openssh-server && sudo systemctl enable --now ssh` "
            "(Fedora/Arch: package openssh, service sshd); or, with Tailscale, `sudo tailscale up --ssh` "
            "(no SSH server or key needed) — an agent cannot do it without sudo"
        )
    return "install and start an OpenSSH server"


def sleep_hook_path() -> Path:
    """Linux: scripts here run (as root) right before sleep and right after wake-up."""
    return Path("/usr/lib/systemd/system-sleep/nodehop")


def has_systemd_run() -> bool:
    return os_name() == "linux" and shutil.which("systemd-run") is not None
