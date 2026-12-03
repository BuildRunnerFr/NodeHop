"""Talking to another machine: SSH for commands, rsync for files.

Works over any network where `ssh <host>` works without a password prompt
(Tailscale SSH or a key in ~/.ssh/authorized_keys). Paths are the same on both
machines by design: NodeHop expects each project at the same absolute path.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import List, Sequence

from nodehop.config import Peer
from nodehop.runner import Runner

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10"]


class SSHTransport:
    def __init__(self, peer: Peer, runner: Runner, extra_path: List[str]):
        self.peer = peer
        self.runner = runner
        self.extra_path = extra_path

    def _wrap(self, argv: Sequence[str]) -> str:
        path = ":".join(self.extra_path + ["$PATH"])
        return f'export PATH="{path}"; ' + shlex.join([str(a) for a in argv])

    def remote(self, argv: Sequence[str], check: bool = True, timeout: float = 120, mutating: bool = True):
        return self.runner.run(
            ["ssh", *SSH_OPTS, self.peer.destination, self._wrap(argv)],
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

    def push_dir(self, local: Path, remote: str, delete: bool, excludes: Sequence[str] = ()) -> None:
        if not local.is_dir():
            raise FileNotFoundError(f"{local} is not a directory")
        self.remote(["mkdir", "-p", remote])
        argv = ["rsync", "-az"]
        if delete:
            argv.append("--delete")
        argv += [f"--exclude={pattern}" for pattern in excludes]
        argv += ["-e", "ssh " + " ".join(SSH_OPTS), f"{local}/", f"{self.peer.destination}:{remote}/"]
        self.runner.run(argv, timeout=1800)
