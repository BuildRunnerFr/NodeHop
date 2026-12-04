"""Helpers for training scripts run by NodeHop (standard library only; PyTorch is optional).

A script that uses them can be stopped on one machine and resumed on another,
at that machine's own scale:

    from nodehop import train

    job = train.Job("checkpoints")                 # Ctrl-C / SIGTERM now ask for a clean stop
    plan = train.batch_plan(256, mb_per_sample=12)  # micro-batch + accumulation that fit here
    state = job.load()                              # latest checkpoint (dict) or None
    for step in range(state["step"] if state else 0, total):
        ...train on `plan.accum` micro-batches of `plan.micro`...
        job.report(step=step, total=total, loss=loss)
        if job.due(step) or job.stop_requested:
            job.save({"step": step + 1, ...}, step + 1)  # atomic, keeps the last few
        if job.stop_requested:
            job.exit()                              # exit code 0: NodeHop moves it

NodeHop runs the script inside its tmux session with NODEHOP_MACHINE and,
after a handoff, NODEHOP_RESUMED=1. Checkpoints live in the project folder,
so they travel with it.
"""

from __future__ import annotations

import json
import os
import pickle
import platform
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional


# ---- what this machine can do ------------------------------------------------
def memory_gb() -> float:
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout
            return int(out.strip()) / 1024 ** 3
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024 ** 2
    except (OSError, ValueError):
        pass
    return 8.0


def device() -> str:
    """Best PyTorch device here: cuda, mps (Apple GPU) or cpu."""
    try:
        import torch  # noqa: WPS433 (optional dependency)

        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
    except ImportError:
        pass
    return "cpu"


def accelerator_memory_gb() -> float:
    """Memory the training can count on: GPU memory with CUDA, else (Apple, CPU) system memory."""
    try:
        import torch

        if torch.cuda.is_available():
            return torch.cuda.get_device_properties(0).total_memory / 1024 ** 3
    except ImportError:
        pass
    return memory_gb()


def machine() -> str:
    return os.environ.get("NODEHOP_MACHINE") or platform.node().split(".")[0]


@dataclass
class BatchPlan:
    micro: int   # samples per forward/backward pass on this machine
    accum: int   # passes accumulated before each optimizer step
    target: int  # effective batch size, the same on every machine

    def __str__(self) -> str:
        return f"{self.micro} × {self.accum} = {self.micro * self.accum} samples per step"


def batch_plan(target: int, mb_per_sample: float, budget_fraction: float = 0.25,
               memory: Optional[float] = None) -> BatchPlan:
    """Split the effective batch `target` into micro-batches that fit this machine.

    `mb_per_sample` is the training memory one sample needs (activations,
    gradients); `budget_fraction` of the machine's memory is allowed. A smaller
    machine gets smaller micro-batches and more accumulation steps, so the
    effective batch, and thus the training, stays the same.
    """
    mem = memory if memory is not None else accelerator_memory_gb()
    fits = max(1, int(mem * 1024 * budget_fraction / max(mb_per_sample, 1e-6)))
    micro = 1
    while micro * 2 <= min(fits, target):
        micro *= 2
    while target % micro:
        micro //= 2
    return BatchPlan(micro=micro, accum=target // micro, target=target)


# ---- the job: clean stop, checkpoints, progress -------------------------------
class Job:
    def __init__(self, directory: str = "checkpoints", every_seconds: float = 60.0, keep: int = 2):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.every = every_seconds
        self.keep = keep
        self.stop_requested = False
        self._last_save = time.monotonic()
        self.resumed = os.environ.get("NODEHOP_RESUMED") == "1"
        for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, signum, frame) -> None:
        if self.stop_requested:  # second signal: the person really wants out
            raise KeyboardInterrupt
        self.stop_requested = True
        print(f"\n[nodehop] stop requested on {machine()}: saving a checkpoint, then exiting", flush=True)

    # checkpoints -----------------------------------------------------------
    def due(self, step: int = 0) -> bool:
        return time.monotonic() - self._last_save >= self.every

    def save(self, state: Dict[str, Any], step: int,
             writer: Optional[Callable[[Any, str], None]] = None) -> Path:
        """Atomically write checkpoint `step` (torch.save when available, pickle otherwise)."""
        writer = writer or _default_writer()
        final = self.dir / f"ckpt-{step:09d}.pt"
        tmp = final.with_suffix(".tmp")
        writer(dict(state, _nodehop={"machine": machine(), "time": time.time(), "step": step}), str(tmp))
        os.replace(tmp, final)
        for old in sorted(self.dir.glob("ckpt-*.pt"))[:-self.keep]:
            old.unlink(missing_ok=True)
        self._last_save = time.monotonic()
        return final

    def latest(self) -> Optional[Path]:
        found = sorted(self.dir.glob("ckpt-*.pt"))
        return found[-1] if found else None

    def load(self, reader: Optional[Callable[[str], Any]] = None) -> Optional[Dict[str, Any]]:
        """Load the latest checkpoint. torch.load / pickle run code stored in the file:
        only load checkpoints your own jobs wrote."""
        path = self.latest()
        if not path:
            return None
        state = (reader or _default_reader())(str(path))
        info = state.get("_nodehop", {})
        print(f"[nodehop] resuming from {path.name} (step {info.get('step')}, saved on {info.get('machine')})",
              flush=True)
        return state

    def exit(self) -> None:
        print(f"[nodehop] checkpoint saved, exiting cleanly on {machine()}", flush=True)
        sys.exit(0)

    # progress (shown by `nodehop resolve` and `nodehop status`) -----------------
    def report(self, **fields: Any) -> None:
        path = Path(".nodehop") / "progress.json"
        path.parent.mkdir(exist_ok=True)
        data = dict(fields, machine=machine(), time=time.time())
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, default=str))
        os.replace(tmp, path)


def _default_writer() -> Callable[[Any, str], None]:
    try:
        import torch

        return lambda obj, path: torch.save(obj, path)
    except ImportError:
        def write(obj, path):
            with open(path, "wb") as fh:
                pickle.dump(obj, fh)
        return write


def _default_reader() -> Callable[[str], Any]:
    try:
        import torch

        return lambda path: torch.load(path, map_location="cpu", weights_only=False)
    except ImportError:
        def read(path):
            with open(path, "rb") as fh:
                return pickle.load(fh)
        return read
