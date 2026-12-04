"""Thin wrapper around subprocess so every command can be logged, dry-run or faked in tests."""

from __future__ import annotations

import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from nodehop.config import home_dir


class CommandError(Exception):
    def __init__(self, argv: Sequence[str], result: subprocess.CompletedProcess):
        self.argv = list(argv)
        self.result = result
        detail = (result.stderr or result.stdout or "").strip()
        super().__init__(f"command failed ({result.returncode}): {shlex.join(self.argv)}\n{detail}")


class Runner:
    def __init__(self, dry_run: bool = False, verbose: bool = False, log_file: Optional[Path] = None):
        self.dry_run = dry_run
        self.verbose = verbose
        self.log_file = log_file if log_file is not None else home_dir() / "nodehop.log"
        self.sleep: Callable[[float], None] = time.sleep

    def log(self, message: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
        print(line, file=sys.stderr)
        if self.dry_run:
            return
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_file, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def run(
        self,
        argv: Sequence[str],
        check: bool = True,
        timeout: Optional[float] = None,
        mutating: bool = True,
        interactive: bool = False,
    ) -> subprocess.CompletedProcess:
        """Run argv. Read-only probes (mutating=False) still run in dry-run mode.

        interactive=True leaves the terminal to the command (e.g. ssh asking for a password).
        """
        argv = [str(a) for a in argv]
        if self.verbose or self.dry_run:
            prefix = "[dry-run] " if (self.dry_run and mutating) else "$ "
            print(prefix + shlex.join(argv), file=sys.stderr)
        if self.dry_run and mutating:
            return subprocess.CompletedProcess(argv, 0, "", "")
        try:
            if interactive:
                result = subprocess.run(argv, text=True, timeout=timeout)
                result.stdout, result.stderr = result.stdout or "", result.stderr or ""
            else:
                result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(argv, 124, "", "timed out")
        except FileNotFoundError:
            result = subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not found")
        if check and result.returncode != 0:
            raise CommandError(argv, result)
        return result
