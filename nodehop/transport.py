"""Talking to another machine: SSH for commands, rsync for files.

Works over any network where `ssh <host>` works without a password prompt
(NodeHop's own key from `nodehop pair`, Tailscale SSH, or any key in
~/.ssh/authorized_keys). Paths may differ between machines: the sender asks
the receiver where each project lives there (`nodehop prepare`).
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import List, Optional, Sequence

from nodehop.config import Peer
from nodehop.runner import Runner

BASE_SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=10",
    # First contact must not stop on a yes/no prompt nobody is there to answer.
    "-o", "StrictHostKeyChecking=accept-new",
]
SSH_OPTS = BASE_SSH_OPTS  # kept for backwards compatibility

# A transfer cut short (sleep, lost network) must leave the other side exactly as it was:
# new files are put in place, and old ones deleted, only once everything has arrived.
SAFE_UPDATES = ["--delay-updates"]


def quote(arg: str) -> str:
    """shlex.quote, plus the words zsh (macOS's login shell) would expand: `=cmd` and `~user`."""
    quoted = shlex.quote(arg)
    if quoted == arg and arg[:1] in ("=", "~"):
        return "'" + arg + "'"
    return quoted


def ssh_opts(key: Optional[Path]) -> List[str]:
    opts = list(BASE_SSH_OPTS)
    if key is not None and key.exists():
        opts += ["-i", str(key)]
    return opts


class SSHTransport:
    def __init__(self, peer: Peer, runner: Runner, extra_path: List[str], ssh_key: Optional[Path] = None):
        self.peer = peer
        self.runner = runner
        self.extra_path = extra_path
        self.opts = ssh_opts(ssh_key) + (["-p", str(peer.port)] if peer.port else [])

    def _wrap(self, argv: Sequence[str]) -> str:
        path = ":".join(self.extra_path + ["$PATH"])
        return f'export PATH="{path}"; ' + " ".join(quote(str(a)) for a in argv)

    def remote(self, argv: Sequence[str], check: bool = True, timeout: float = 120, mutating: bool = True):
        return self.runner.run(
            ["ssh", *self.opts, self.peer.destination, self._wrap(argv)],
            check=check,
            timeout=timeout,
            mutating=mutating,
        )

    def nodehop(self, *args: str, check: bool = True, timeout: float = 120, mutating: bool = True):
        return self.remote([self.peer.nodehop_bin, *args], check=check, timeout=timeout, mutating=mutating)

    def is_up(self) -> bool:
        """True when the peer answers and has NodeHop installed (i.e. it is awake)."""
        result = self.nodehop("ping", check=False, timeout=20, mutating=False)
        return result.returncode == 0

    def prepare(self, name: str, module: str, origin_path: str, origin_home: str, timeout: float = 60) -> dict:
        """Ask the peer where `name` lives there (registering it if new) and where its inbox is.

        Runs even in dry-run (passing -n along) so the plan shows real paths.
        """
        args = ["prepare", name, "--module", module, "--origin-path", origin_path, "--origin-home", origin_home]
        if self.runner.dry_run:
            args = ["-n", *args]
        result = self.nodehop(*args, timeout=timeout, mutating=False)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def _rsync(self, argv: Sequence[str], timeout: float) -> None:
        # The remote paths below are quoted for the remote shell, which is what rsync before
        # 3.2.4 and openrsync (macOS) need. Newer rsync escapes them itself, and the quotes
        # would then end up in the path: ask it for the old behaviour, so one form works everywhere.
        os.environ["RSYNC_OLD_ARGS"] = "1"
        self.runner.run(argv, timeout=timeout)

    def push_dir(self, local: Path, remote: str, delete: bool, excludes: Sequence[str] = (),
                 timeout: float = 1800) -> None:
        if not local.is_dir():
            raise FileNotFoundError(f"{local} is not a directory")
        self.remote(["mkdir", "-p", remote])
        argv = ["rsync", "-az", *SAFE_UPDATES]
        if delete:
            argv.append("--delete-after")
        argv += [f"--exclude={pattern}" for pattern in excludes]
        # The remote shell splits paths on spaces: quote them (see _rsync).
        argv += ["-e", shlex.join(["ssh", *self.opts]), f"{local}/", f"{self.peer.destination}:{shlex.quote(remote + '/')}"]
        self._rsync(argv, timeout)

    def pull_dir(self, remote: str, local: Path, delete: bool, excludes: Sequence[str] = ()) -> None:
        """Copy a directory of the peer into `local` (the reverse of push_dir)."""
        self.runner.run(["mkdir", "-p", str(local)])
        argv = ["rsync", "-az", *SAFE_UPDATES]
        if delete:
            argv.append("--delete-after")
        argv += [f"--exclude={pattern}" for pattern in excludes]
        argv += ["-e", shlex.join(["ssh", *self.opts]), f"{self.peer.destination}:{shlex.quote(remote + '/')}", f"{local}/"]
        self._rsync(argv, 1800)
