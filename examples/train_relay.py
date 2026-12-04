"""Demo: a PyTorch training that NodeHop can move between machines mid-run.

    nodehop on . --command ".venv/bin/python train_relay.py"

It learns a synthetic classification task (no download) with an MLP. Every
machine picks its own micro-batch from its memory (`train.batch_plan`) and
accumulates gradients up to the same effective batch, so the training is the
same wherever it runs, only faster or slower. Ctrl-C (sent by NodeHop before
a handoff) saves a checkpoint and exits; the next machine resumes from it.
"""

from __future__ import annotations

import argparse
import time

import torch
import torch.nn as nn

from nodehop import train

p = argparse.ArgumentParser()
p.add_argument("--steps", type=int, default=6000)
p.add_argument("--batch", type=int, default=512, help="effective batch, identical on every machine")
p.add_argument("--width", type=int, default=2048)
p.add_argument("--samples", type=int, default=200_000)
args = p.parse_args()

SEED, FEATURES, CLASSES = 1234, 512, 16
dev = torch.device(train.device())
plan = train.batch_plan(args.batch, mb_per_sample=40)
job = train.Job("checkpoints", every_seconds=60, keep=1)  # one file to send: bandwidth matters

# ---- data: deterministic, so every machine rebuilds exactly the same set --------
g = torch.Generator().manual_seed(SEED)
X = torch.randn(args.samples, FEATURES, generator=g)
teacher = torch.randn(FEATURES, CLASSES, generator=g)
Y = (torch.tanh(X @ teacher) + 0.3 * torch.randn(args.samples, CLASSES, generator=g)).argmax(1)


def batch_indices(step: int) -> torch.Tensor:
    """Samples for optimizer step `step`: a fixed permutation per epoch, so the position is just the step."""
    start = step * args.batch
    epoch, offset = divmod(start, args.samples)
    perm = torch.randperm(args.samples, generator=torch.Generator().manual_seed(SEED + epoch))
    idx = perm[offset:offset + args.batch]
    if len(idx) < args.batch:  # wrap into the next epoch
        nxt = torch.randperm(args.samples, generator=torch.Generator().manual_seed(SEED + epoch + 1))
        idx = torch.cat([idx, nxt[: args.batch - len(idx)]])
    return idx


# ---- model, optimizer, resume --------------------------------------------------
torch.manual_seed(SEED)
model = nn.Sequential(
    nn.Linear(FEATURES, args.width), nn.GELU(),
    nn.Linear(args.width, args.width), nn.GELU(),
    nn.Linear(args.width, args.width), nn.GELU(),
    nn.Linear(args.width, CLASSES),
).to(dev)
opt = torch.optim.AdamW(model.parameters(), lr=3e-4)
loss_fn = nn.CrossEntropyLoss()

state = job.load()
step = 0
if state:
    model.load_state_dict(state["model"])
    opt.load_state_dict(state["optimizer"])
    step = state["step"]

params = sum(p.numel() for p in model.parameters()) / 1e6
print(f"[train] {train.machine()} · device {dev} · {train.memory_gb():.0f} GB · model {params:.1f}M params", flush=True)
print(f"[train] batch plan here: {plan}  ·  starting at step {step}/{args.steps}", flush=True)


def checkpoint(at: int) -> None:
    job.save({"model": model.state_dict(), "optimizer": opt.state_dict(), "step": at,
              "plan": str(plan)}, at)


t0, done_samples, loss_value = time.time(), 0, float("nan")
while step < args.steps:
    idx = batch_indices(step)
    opt.zero_grad(set_to_none=True)
    total = 0.0
    for chunk in idx.split(plan.micro):
        xb, yb = X[chunk].to(dev), Y[chunk].to(dev)
        loss = loss_fn(model(xb), yb) * (len(chunk) / args.batch)
        loss.backward()
        total += loss.item()
    opt.step()
    step += 1
    done_samples += args.batch
    loss_value = total
    if step % 50 == 0 or step == args.steps:
        rate = done_samples / max(time.time() - t0, 1e-6)
        print(f"[train] {train.machine()} step {step:>5}/{args.steps}  loss {loss_value:.4f}  "
              f"{rate:,.0f} samples/s  (micro {plan.micro} × {plan.accum})", flush=True)
        job.report(step=step, total=args.steps, loss=round(loss_value, 4), samples_per_s=round(rate),
                   plan=str(plan), device=str(dev))
    if job.due() or job.stop_requested:
        checkpoint(step)
    if job.stop_requested:
        job.exit()

checkpoint(step)
print(f"[train] finished on {train.machine()}: {args.steps} steps, final loss {loss_value:.4f}", flush=True)
