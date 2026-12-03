"""Command-line interface: `nodehop <command>`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from nodehop import __version__, hooks
from nodehop.config import Config, ConfigError, Peer, Project
from nodehop.core import NodeHop
from nodehop.modules import MODULES
from nodehop.runner import CommandError, Runner


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodehop",
        description="Hand off running agent work between your machines when you close the lid.",
    )
    p.add_argument("--version", action="version", version=f"nodehop {__version__}")
    p.add_argument("-n", "--dry-run", action="store_true", help="print what would run, change nothing")
    p.add_argument("-v", "--verbose", action="store_true", help="print every command")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create this machine's config")
    s.add_argument("--name", required=True, help="name of this machine, e.g. macbook")
    s.add_argument("--primary", help="name of the main machine (default: this one)")
    s.add_argument("--force", action="store_true", help="overwrite an existing config")

    s = sub.add_parser("peer", help="manage the other machines")
    peer_sub = s.add_subparsers(dest="peer_command", required=True)
    a = peer_sub.add_parser("add", help="add or update a machine")
    a.add_argument("name")
    a.add_argument("--host", required=True, help="SSH host, e.g. the Tailscale name 'mac-mini'")
    a.add_argument("--user", help="SSH user (default: your ssh config)")
    a.add_argument("--bin", default="nodehop", help="path of nodehop on that machine")
    a.add_argument("--default", action="store_true", help="hand off to this machine by default")
    r = peer_sub.add_parser("remove")
    r.add_argument("name")

    s = sub.add_parser("project", help="manage tracked projects")
    proj_sub = s.add_subparsers(dest="project_command", required=True)
    a = proj_sub.add_parser("add", help="track a project (same path on every machine)")
    a.add_argument("path", nargs="?", default=".")
    a.add_argument("--name", help="short name (default: folder name)")
    a.add_argument("--module", default="claude-code", choices=sorted(MODULES))
    r = proj_sub.add_parser("remove")
    r.add_argument("name")

    sub.add_parser("status", help="show who owns what")

    s = sub.add_parser("start", help="start the agent for a project in a managed tmux session")
    s.add_argument("project")
    s.add_argument("--resume", action="store_true", help="resume the latest session instead of a new one")

    s = sub.add_parser("attach", help="open the agent's terminal (tmux attach)")
    s.add_argument("project")

    s = sub.add_parser("stop", help="stop the agent for a project")
    s.add_argument("project")

    s = sub.add_parser("handoff", help="move projects to another machine now")
    s.add_argument("projects", nargs="*", help="default: every project owned here")
    s.add_argument("--to", help="target machine (default: the default peer)")
    s.add_argument("--reason", default="manual")
    s.add_argument("--force", action="store_true", help="hand off even if not owned here")

    s = sub.add_parser("pull", help="bring a project back to this machine")
    s.add_argument("project")

    s = sub.add_parser("sync", help="pre-copy owned projects to the target, without handing off")
    s.add_argument("--to")

    s = sub.add_parser("watch", help="hand work back to its origin as soon as it is awake")
    s.add_argument("--once", action="store_true")

    sub.add_parser("on-sleep", help="called by SleepWatcher when the lid closes")
    sub.add_parser("on-wake", help="called by SleepWatcher when the machine wakes up")

    s = sub.add_parser("install-hooks", help="set up SleepWatcher and launchd on macOS")
    s.add_argument("--sync-interval", type=int, default=300, help="seconds between pre-syncs")

    sub.add_parser("ping", help="answer peers checking that this machine is awake")

    s = sub.add_parser("receive", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--from", dest="origin", required=True)
    s.add_argument("--meta", default="{}")
    return p


def cmd_init(args) -> int:
    if Config.path().exists() and not args.force:
        print(f"config already exists at {Config.path()} (use --force to overwrite)", file=sys.stderr)
        return 1
    cfg = Config(machine=args.name, primary=args.primary or args.name)
    print(f"wrote {cfg.save()}")
    return 0


def cmd_peer(args, cfg: Config) -> int:
    if args.peer_command == "add":
        if args.name == cfg.machine:
            raise ConfigError("a peer cannot have this machine's own name")
        cfg.peers[args.name] = Peer(name=args.name, host=args.host, user=args.user, nodehop_bin=args.bin)
        if args.default:
            cfg.default_target = args.name
    else:
        cfg.peers.pop(args.name, None)
        if cfg.default_target == args.name:
            cfg.default_target = None
    cfg.save()
    return 0


def cmd_project(args, cfg: Config) -> int:
    if args.project_command == "add":
        path = Path(args.path).expanduser().resolve()
        if not path.is_dir():
            raise ConfigError(f"{path} is not a directory")
        if path in (Path("/"), Path.home()) or len(path.parts) < 3:
            raise ConfigError(f"refusing to track {path}: pick a project folder, not a top-level one")
        name = args.name or path.name
        cfg.projects[name] = Project(name=name, path=str(path), module=args.module)
        print(f"tracking {name} -> {path} ({args.module})")
    else:
        cfg.projects.pop(args.name, None)
    cfg.save()
    return 0


def cmd_status(hop: NodeHop) -> int:
    rows = hop.status()
    if not rows:
        print("no projects yet: `nodehop project add <path>`")
        return 0
    print(f"this machine: {hop.me}")
    for r in rows:
        here = " (running here)" if r["running_here"] else ""
        print(f"  {r['project']:<20} on {r['owner']}{here}  session={r['session_id'] or '-'}  updated={r['updated'] or '-'}")
    return 0


def run(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "ping":
        try:
            name = Config.load().machine
        except ConfigError:
            name = "unconfigured"
        print(f"nodehop {__version__} on {name}: ok")
        return 0

    cfg = Config.load()
    if args.command == "peer":
        return cmd_peer(args, cfg)
    if args.command == "project":
        return cmd_project(args, cfg)

    runner = Runner(dry_run=args.dry_run, verbose=args.verbose)
    hop = NodeHop(cfg, runner)
    c = args.command
    if c == "status":
        return cmd_status(hop)
    if c == "start":
        hop.start(args.project, resume=args.resume)
        print(f"attach with: nodehop attach {args.project}")
        return 0
    if c == "attach":
        session = f"nh-{cfg.project(args.project).name}"
        os.execvp("tmux", ["tmux", "attach", "-t", f"={session}"])
    if c == "stop":
        hop.stop(args.project)
        return 0
    if c == "handoff":
        names = args.projects or hop.owned_here()
        done = hop.handoff(names, cfg.target(args.to), reason=args.reason, force=args.force)
        return 0 if len(done) == len(names) else 1
    if c == "pull":
        hop.pull(args.project)
        return 0
    if c == "sync":
        hop.sync(cfg.target(args.to))
        return 0
    if c == "watch":
        hop.watch(once=args.once)
        return 0
    if c == "on-sleep":
        hop.on_sleep()
        return 0
    if c == "on-wake":
        hop.on_wake()
        return 0
    if c == "receive":
        hop.receive(args.project, args.origin, json.loads(args.meta))
        return 0
    if c == "install-hooks":
        exe = shutil.which("nodehop") or os.path.abspath(sys.argv[0])
        written, todo = hooks.install(exe, cfg.machine == cfg.primary, cfg.extra_path, args.sync_interval)
        print("wrote:\n  " + "\n  ".join(written))
        print("now run:\n  " + "\n  ".join(todo))
        return 0
    raise AssertionError(c)


def main(argv: Optional[List[str]] = None) -> int:
    try:
        return run(argv)
    except (ConfigError, KeyError, ValueError, RuntimeError, CommandError, TimeoutError) as exc:
        print(f"nodehop: {exc}", file=sys.stderr)
        return 1
