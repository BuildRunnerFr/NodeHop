"""Command-line interface: `nodehop <command>`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from nodehop import __version__, deploy, doctor, hooks, pairing, ui
from nodehop.config import DEFAULT_EXTRA_PATH, Config, ConfigError, Peer, Project
from nodehop.core import NodeHop
from nodehop.modules import MODULES
from nodehop.modules.base import tmux as tmux_argv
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

    s = sub.add_parser("setup", help="one-shot setup for this machine (safe to re-run): config, SSH key, checks, pairing token")
    s.add_argument("--name", help="name of this machine, e.g. macbook (required the first time)")
    s.add_argument("--primary", action="store_true", help="this is the machine you work on (it hands off when its lid closes)")
    s.add_argument("--workspace", help="folder for projects received from other machines (default: same place as on the sender, relative to home)")
    s.add_argument("--host", action="append", help="host name other machines should use to reach this one (repeatable)")
    s.add_argument("--json", action="store_true", help="machine-readable output, for agents")
    s.add_argument("--no-wizard", action="store_true", help="never ask questions, even in a terminal")

    s = sub.add_parser("deploy", help="install NodeHop on another machine over SSH and pair both ways")
    s.add_argument("destination", help="user@host[:port] of the other machine, e.g. alice@mac-mini.tailnet.ts.net")
    s.add_argument("--name", help="name for that machine (default: from its host name)")
    s.add_argument("--no-hooks", action="store_true", help="do not install its background job")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("onboard", help="guided setup, step by step (agents: --json, then run `next.command`)")
    s.add_argument("--json", action="store_true", help="print the next step (questions + command) for an agent")
    s.add_argument("--skip", action="append", default=[], help="treat this step as skipped (repeatable)")

    s = sub.add_parser("config", help="read or change a setting")
    s.add_argument("action", choices=["get", "set"])
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?", help="JSON (e.g. 5, true, [\"a\"]) or plain text")

    s = sub.add_parser("uninstall", help="remove NodeHop from this machine (and, with --everywhere, from the paired ones)")
    s.add_argument("--everywhere", action="store_true", help="also uninstall it on every paired machine (run on the primary)")
    s.add_argument("--keep-key", action="store_true", help="keep NodeHop's SSH key")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("discover", help="list the other machines on your Tailscale network")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("invite", help="print this machine's pairing token")
    s.add_argument("--host", action="append", help="host name other machines should use to reach this one (repeatable)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("pair", help="pair with another machine using its token (run on both sides)")
    s.add_argument("token")
    s.add_argument("--host", help="override the host used to reach that machine")
    s.add_argument("--default", action="store_true", help="hand off to that machine by default")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("doctor", help="check everything this machine needs, with fixes")
    s.add_argument("--json", action="store_true", help="machine-readable output, for agents")
    s.add_argument("--offline", action="store_true", help="skip contacting peers")

    s = sub.add_parser("init", help="create this machine's config (low level; prefer setup)")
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
    a = proj_sub.add_parser("add", help="track a project (other machines pick their own path for it)")
    a.add_argument("path", nargs="?", default=".")
    a.add_argument("--name", help="short name (default: folder name)")
    a.add_argument("--module", default="claude-code", choices=sorted(MODULES))
    r = proj_sub.add_parser("remove")
    r.add_argument("name")

    s = sub.add_parser("on", help="protect a project: pre-sync, hand off at sleep, fallback (adds it if new)")
    s.add_argument("target", nargs="?", default=".", help="project name or folder (default: current folder)")
    s.add_argument("--name", help="short name when adding a folder (default: folder name)")
    s.add_argument("--agent", choices=["claude", "codex"], help="which agent runs in this project (default: claude)")
    s.add_argument("--command", dest="command_line", help="run this command instead of an agent (e.g. a training script)")

    s = sub.add_parser("off", help="stop protecting a project (nothing is deleted)")
    s.add_argument("target", nargs="?", default=".", help="project name or folder (default: current folder)")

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

    s = sub.add_parser("pull", help="bring projects back to this machine (this machine connects; the other never has to)")
    s.add_argument("projects", nargs="*", help="default: everything sent away from here at sleep")

    s = sub.add_parser("sync", help="pre-copy owned projects to the target, without handing off")
    s.add_argument("--to")

    s = sub.add_parser("watch", help="server: resume the primary's work if it goes silent without going to sleep")
    s.add_argument("--once", action="store_true")

    sub.add_parser("on-sleep", help="called by SleepWatcher when the lid closes")
    sub.add_parser("on-wake", help="called by SleepWatcher when the machine wakes up")

    s = sub.add_parser("install-hooks", help="background jobs: sleep/wake + pre-sync (primary), fallback watcher (server)")
    s.add_argument("--sync-interval", type=int, default=30, help="seconds between heartbeats (copies follow presync_seconds)")
    s.add_argument("--apply", action="store_true", help="also run the follow-up commands that need no sudo (may brew install sleepwatcher)")
    s.add_argument("--json", action="store_true")

    sub.add_parser("ping", help="answer peers checking that this machine is awake")

    s = sub.add_parser("prepare", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--module", default="claude-code")
    s.add_argument("--origin-path", required=True)
    s.add_argument("--origin-home")

    s = sub.add_parser("resolve", help="two agents worked in parallel: see both and choose which to keep")
    s.add_argument("project", nargs="?")
    s.add_argument("--keep", choices=["here", "there", "merge"], help="decide without asking (merge = keep here, brief it on the other's work)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("gui-ask", help=argparse.SUPPRESS)
    s.add_argument("project")

    s = sub.add_parser("pause", help=argparse.SUPPRESS)
    s.add_argument("project")

    s = sub.add_parser("progress", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--since", type=float, default=0)

    s = sub.add_parser("heartbeat", help=argparse.SUPPRESS)
    s.add_argument("--from", dest="origin", required=True)
    s.add_argument("--meta", default="{}")

    s = sub.add_parser("claims", help=argparse.SUPPRESS)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("abandon", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--to", required=True)

    s = sub.add_parser("release", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--to", required=True)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("released", help=argparse.SUPPRESS)
    s.add_argument("project")
    s.add_argument("--to", required=True)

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
        if pairing.revoke(args.name):
            print(f"removed {args.name}'s key from {pairing.authorized_keys_path()}")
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


def find_project(cfg: Config, target: str) -> Optional[str]:
    if target in cfg.projects:
        return target
    path = str(Path(target).expanduser().resolve())
    for name, project in cfg.projects.items():
        if project.path == path or path.startswith(project.path.rstrip("/") + "/"):
            return name
    return None


def cmd_on_off(args, cfg: Config, runner: Runner) -> int:
    name = find_project(cfg, args.target)
    if args.command == "on" and name is None:
        path = Path(args.target).expanduser().resolve()
        if not path.is_dir() or path in (Path("/"), Path.home()) or len(path.parts) < 3:
            raise ConfigError(f"{args.target}: not a project of NodeHop, nor a project folder")
        name = args.name or path.name
        cfg.projects[name] = Project(name=name, path=str(path))
    if name is None:
        raise ConfigError(f"{args.target}: not a project of NodeHop")
    cfg.projects[name].active = args.command == "on"
    if args.command == "on" and getattr(args, "command_line", None):
        cfg.projects[name].command = args.command_line
        cfg.projects[name].module = "command"
    elif args.command == "on" and getattr(args, "agent", None):
        from nodehop.modules import AGENTS

        cfg.projects[name].module = AGENTS[args.agent]
    cfg.save()
    hop = NodeHop(cfg, runner)
    if args.command == "on":
        print(f"{name}: protected ({cfg.projects[name].path})")
    else:
        print(f"{name}: no longer protected (nothing deleted; `nodehop on {name}` to resume)")
    if cfg.primary == cfg.machine and cfg.peers:
        try:  # tell the server now: first copy, or "stop covering this one"
            hop.sync(cfg.target(), force_copy=args.command == "on")
        except Exception as exc:
            print(f"(could not reach the server now: {exc}; the next sync will)")
    return 0


def show_conflict(report: dict) -> None:
    from nodehop import gui

    now = time.time()
    ui.title(f"Two agents worked in parallel on {report['project']}")
    print("  " + gui.headline(report) + "\n")
    most = max([(report[k].get("tool_calls", report[k].get("actions")) or 0) for k in ("here", "there")] + [1])
    for key in ("here", "there"):
        p = report[key]
        label = p["machine"] + (" · this machine" if key == "here" else "")
        print("  " + ui.style(f"┌─ {label} ", "bold") + ui.style("─" * max(2, 56 - len(label)), "dim"))
        for row, value in gui.side_lines(p, report["since"], now):
            if row == "Status":
                colour = "green" if p.get("busy") else ("cyan" if p.get("running") else "yellow")
                value = ui.style("● " + value, colour)
            print(f"  │ {row:<14}{value}")
        tools = p.get("tool_calls", p.get("actions")) or 0
        bar = "█" * max(1 if tools else 0, round(30 * tools / most))
        print(f"  │ {'Work done':<14}{ui.style(bar.ljust(30), 'magenta')} {tools} actions")
        print("  " + ui.style("└" + "─" * 59, "dim") + "\n")


def cmd_resolve(args, hop: NodeHop) -> int:
    names = [args.project] if args.project else [n for n in hop.config.projects if hop.in_conflict(n)]
    if not names:
        print("no conflict: nothing to resolve")
        return 0
    for name in names:
        report = hop.conflict_report(name)
        keep = args.keep
        if not keep and not args.json and ui.interactive():
            show_conflict(report)
            here, there = report["here"]["machine"], report["there"]["machine"]
            pick = ui.select(
                "Which one do you keep?",
                [f"Keep {here}", f"Keep {there}", f"Keep {here} + give it {there}'s work", "Decide later"],
                [f"{there}'s version is set aside in a backup", f"{here}'s version is set aside in a backup",
                 f"the agent compares both and brings in what is useful", "both stay paused/as they are"],
            )
            keep = ["here", "there", "merge", None][pick]
        if not keep:
            if args.json:
                print(json.dumps(report))
            else:
                show_conflict(report) if not ui.interactive() else None
                print(f"  later: nodehop resolve {name} --keep here|there|merge")
            continue
        result = hop.resolve(name, keep)
        if args.json:
            print(json.dumps(dict(result, report=report)))
        else:
            ui.ok(f"{name}: kept {report['here']['machine'] if keep != 'there' else report['there']['machine']}'s version"
                  + (", agent briefed on the other's work" if keep == "merge" else ""))
    return 0


def cfg_active(hop: NodeHop, name: str) -> bool:
    return hop.config.projects[name].active


def cmd_status(hop: NodeHop) -> int:
    rows = hop.status()
    if not rows:
        print("no projects yet: `nodehop project add <path>`")
        return 0
    print(f"this machine: {hop.me}")
    for r in rows:
        here = " (running here)" if r["running_here"] else ""
        here += "" if cfg_active(hop, r["project"]) else "  [off]"
        here += "  [CONFLICT: run `nodehop resolve`]" if hop.in_conflict(r["project"]) else ""
        print(f"  {r['project']:<20} on {r['owner']}{here}  session={r['session_id'] or '-'}  updated={r['updated'] or '-'}")
    return 0


def emit(args, data: dict, text: str) -> None:
    print(json.dumps(data, indent=2) if getattr(args, "json", False) else text)


def do_setup(runner: Runner, name: Optional[str], primary: Optional[bool], workspace: Optional[str] = None, hosts: Optional[List[str]] = None):
    """Create or update this machine's config and key. primary=None keeps the current role."""
    cfg = doctor.load_config()
    if cfg is None:
        if not name:
            raise ConfigError("first run: pass --name <this machine>, e.g. --name macbook")
        cfg = Config(machine=name, primary=name if primary else "")
    elif name and name != cfg.machine:
        if cfg.peers:
            raise ConfigError(f"this machine is already set up and paired as '{cfg.machine}' ({Config.path()})")
        cfg.machine = name
    if primary:
        cfg.primary = cfg.machine
    elif primary is False and cfg.primary == cfg.machine:
        cfg.primary = ""
    if workspace:
        cfg.workspace = workspace
    if not runner.dry_run:
        cfg.save()
    pairing.ensure_key(cfg, runner)
    hosts = hosts or pairing.local_hosts(runner)
    token = pairing.make_token(cfg, hosts) if cfg.ssh_key_path().exists() else None
    checks = doctor.run_checks(cfg, runner, peers=False)
    role = "primary" if cfg.primary == cfg.machine else "secondary"
    data = {"machine": cfg.machine, "role": role, "hosts": hosts, "token": token, "checks": checks, "healthy": doctor.healthy(checks)}
    return cfg, data


def wizard(runner: Runner) -> int:
    ui.title("NodeHop setup")
    print("  Hands your running agents over to another machine when you close the lid.\n")
    existing = doctor.load_config()
    local_name = runner.run(["scutil", "--get", "ComputerName"], check=False, mutating=False).stdout.strip() or pairing.socket.gethostname()
    default_name = existing.machine if existing else pairing.suggested_name(local_name or "macbook")
    name = ui.ask("Name for this machine?", default_name)
    is_primary = existing.primary == existing.machine if existing else True
    choice = ui.select(
        "What is this machine?",
        ["Primary", "Secondary"],
        ["the laptop you work on and close", "always on, takes over while the primary sleeps"],
        default=0 if is_primary else 1,
    )
    primary = choice == 0
    cfg, data = do_setup(runner, name, primary)
    ui.ok(f"{cfg.machine} set up as {data['role']} (config: {Config.path()})")
    for c in data["checks"]:
        if c["status"] == "fail" and c["id"] != "peers":
            ui.fail(f"{c['id']}: {c['detail']}")
            ui.warn(f"fix: {c['fix']}")

    other_role = "secondary" if primary else "primary"
    peers = pairing.tailnet_peers(runner)
    options, hints, hosts = [], [], []
    for p in peers:
        options.append(p["name"])
        hints.append(f"{p['host']} · {p['os'] or '?'} · {'online' if p['online'] else 'offline'}")
        hosts.append(p["host"])
    options += ["Another address…", "Later"]
    hints += ["a host name or IP reachable over SSH", "pair later with `nodehop invite` / `nodehop pair`"]
    print()
    if not primary:
        ui.warn("Tip: run this wizard on the primary (the laptop) instead: it connects to this machine, never the reverse.")
    pick = ui.select(f"Which machine is the {other_role}?", options, hints)
    if pick == len(options) - 1:
        ui.step("Later: run `nodehop deploy user@host` here, or `nodehop invite` and `nodehop pair` on each side.")
        return 0
    host = ui.ask("Host name or IP?") if pick == len(options) - 2 else hosts[pick]
    user = ui.ask(f"User name on {host.split('.')[0]}?", pairing.getpass.getuser())
    other_name = ui.ask("Name for that machine?", pairing.suggested_name(options[pick] if pick < len(peers) else host))
    if not ui.confirm(f"Install NodeHop on {user}@{host} and pair it with {cfg.machine}?"):
        return 0
    print()
    try:
        report = deploy.deploy(cfg, runner, f"{user}@{host}", name=other_name, interactive=True, say=ui.step)
    except deploy.DeployError as exc:
        ui.fail(str(exc))
        return 1
    return show_deploy(report, cfg)


def show_deploy(report: dict, cfg: Config) -> int:
    name = report.get("peer_name", report["peer"])
    ui.ok(f"NodeHop installed on {name} ({report['install']})")
    if report.get("this_to_peer"):
        ui.ok(f"{cfg.machine} → {name}: ok")
    else:
        ui.fail(f"{cfg.machine} → {name}: no answer")
    for c in report.get("remote_checks", []):
        if c["status"] == "fail" and c["id"] not in ("peers",):
            ui.warn(f"on {name}: {c['id']}: {c['detail']} → {c['fix']}")
    print()
    ui.step("Next, on the primary: `nodehop project add <folder>`, then `nodehop install-hooks`.")
    return 0 if report.get("this_to_peer") else 1


def cmd_uninstall(args) -> int:
    from nodehop import uninstall

    runner = Runner(dry_run=args.dry_run, verbose=args.verbose)
    cfg = doctor.load_config()
    where = "this machine" + (f" and {', '.join(cfg.peers)}" if args.everywhere and cfg and cfg.peers else "")
    if not (args.yes or args.dry_run):
        if not ui.interactive():
            raise ConfigError("pass --yes to uninstall without a terminal to confirm in")
        print("NodeHop's background jobs, app, keys, config, backups and logs will be removed from "
              f"{where}. Your projects, agents and their conversations stay.")
        if not ui.confirm(f"Uninstall NodeHop from {where}?", default=False):
            return 1
    report = uninstall.uninstall(runner, cfg, everywhere=args.everywhere, keep_key=args.keep_key,
                                 say=(lambda m: None) if args.json else ui.step)
    if args.json:
        print(json.dumps(report))
        return 0
    for line in report["done"]:
        ui.ok(line)
    if report["left"]:
        ui.warn("left for you:")
        for line in report["left"]:
            print("      " + line)
    return 0


def cmd_config(args) -> int:
    cfg = Config.load()
    data = cfg.to_dict()
    if args.action == "get":
        print(json.dumps(data if not args.key else data.get(args.key), indent=2))
        return 0
    if not args.key or args.value is None:
        raise ConfigError("usage: nodehop config set <key> <value>")
    if args.key not in data:
        raise ConfigError(f"unknown setting '{args.key}' (known: {', '.join(sorted(data))})")
    try:
        value = json.loads(args.value)
    except ValueError:
        value = args.value
    if args.key == "unattended":
        # One setting, each agent's own flags: Claude Code's permission mode; for Codex, no
        # approval prompts but a sandbox limited to the project folder.
        args_wo = [a for i, a in enumerate(cfg.claude_args)
                   if a != "--permission-mode" and (i == 0 or cfg.claude_args[i - 1] != "--permission-mode")]
        cfg.claude_args = args_wo + (["--permission-mode", str(value)] if value and value != "default" else [])
        codex_wo = []
        skip = False
        for i, a in enumerate(cfg.codex_args):
            if skip:
                skip = False
                continue
            if a == "-c" and i + 1 < len(cfg.codex_args) and cfg.codex_args[i + 1].startswith(("approval_policy=", "sandbox_mode=")):
                skip = True
                continue
            codex_wo.append(a)
        cfg.codex_args = codex_wo + (["-c", 'approval_policy="never"', "-c", 'sandbox_mode="workspace-write"']
                                     if value and value != "default" else [])
    setattr(cfg, args.key, value)
    cfg.save()
    print(f"{args.key} = {json.dumps(value)}")
    return 0


def onboard_wizard(runner: Runner) -> int:
    """The same steps as `nodehop onboard --json`, asked in the terminal."""
    import subprocess

    from nodehop import onboard

    skipped: List[str] = []
    ui.title("NodeHop onboarding")
    print("  Your agents keep working when you close the lid. A few questions, then NodeHop does the rest.\n")
    while True:
        p = onboard.plan(runner, skip=skipped)
        marks = {"done": ui.style("✓", "green"), "skipped": ui.style("–", "dim"),
                 "todo": ui.style("○", "dim"), "needs-person": ui.style("!", "yellow")}
        print("  " + "   ".join(f"{marks[st['status']]} {st['title']}" for st in p["steps"]) + "\n")
        step = p["next"]
        if p["complete"] or step is None:
            for line in p.get("summary", []):
                ui.ok(line)
            return 0
        if step["id"] == "check":
            cfg = doctor.load_config()
            checks = doctor.run_checks(cfg, runner)
            for c in checks:
                if c["status"] != "ok":
                    (ui.fail if c["status"] == "fail" else ui.warn)(f"{c['id']}: {c['detail']}")
                    if c["fix"]:
                        print(ui.style(f"      fix: {c['fix']}", "dim"))
            if doctor.healthy(checks):
                ui.ok("All good.")
            return 0 if doctor.healthy(checks) else 1
        print(ui.style(f"  {step['title']}", "bold") + ui.style(f"  — {step['why']}", "dim"))
        answers: Dict[str, str] = {}
        for q in step["questions"]:
            if q.get("when") and any(answers.get(k) != v for k, v in q["when"].items()):
                continue
            default = q.get("default")
            if q["id"] == "other_name" and not default and answers.get("host"):
                default = pairing.suggested_name(answers["host"])
            if q.get("choices"):
                labels = [c["label"] for c in q["choices"]] + (["Other…"] if q["id"] == "host" else [])
                values = [c["value"] for c in q["choices"]]
                start = values.index(default) if default in values else 0
                pick = ui.select(q["ask"], labels, default=start)
                answers[q["id"]] = values[pick] if pick < len(values) else ui.ask("Host name or IP?")
            else:
                answers[q["id"]] = ui.ask(q["ask"], default)
        command = onboard.fill_command(step, answers)
        if command is None:
            skipped.append(step["id"])
            continue
        command = command.replace(" --json", "")
        print(ui.style(f"  $ {command}", "dim"))
        if subprocess.run(command, shell=True).returncode != 0:
            if step.get("if_it_fails"):
                ui.warn(step["if_it_fails"])
            again = ui.select("That did not work. What now?", ["Try again", "Skip this step", "Stop here"])
            if again == 1:
                skipped.append(step["id"])
            elif again == 2:
                return 1
        print()


def cmd_setup(args, runner: Runner) -> int:
    if not (args.name or args.json or args.no_wizard) and ui.interactive():
        return onboard_wizard(runner)
    cfg, data = do_setup(runner, args.name, True if args.primary else None, args.workspace, args.host)
    token = data["token"]
    checks = data["checks"]
    role = data["role"]
    text = (
        f"{cfg.machine} is set up ({role}), config in {Config.path()}\n\n{doctor.summary(checks)}\n\n"
        f"Pairing token (run `nodehop pair <token>` on the other machine):\n{token}"
    )
    emit(args, data, text)
    return 0


def cmd_invite(args, cfg: Config, runner: Runner) -> int:
    hosts = args.host or pairing.local_hosts(runner)
    token = pairing.make_token(cfg, hosts)
    emit(args, {"machine": cfg.machine, "hosts": hosts, "token": token}, token)
    return 0


def cmd_pair(args, cfg: Config, runner: Runner) -> int:
    info = pairing.parse_token(args.token)
    result = pairing.pair_with(cfg, info, host=args.host, default=args.default, dry_run=runner.dry_run)
    name, host = result["peer"], result["host"]
    if not runner.dry_run:
        cfg.save()
    is_primary = cfg.primary == cfg.machine
    reachable = NodeHop(cfg, runner).transport(name).is_up() if is_primary else None
    my_token = pairing.make_token(cfg, pairing.local_hosts(runner))
    data = {
        **result,
        "peer_reachable": reachable,
        "token": my_token,
        "next": None if (reachable or not is_primary) else f"on {name}: nodehop pair {my_token}",
    }
    if is_primary:
        lines = [f"paired with {name} ({info['user']}@{host})"]
        if reachable:
            lines.append(f"{name} answers over SSH: ready")
        else:
            lines.append(f"{name} does not accept this machine yet. On {name}, run:\n  nodehop pair {my_token}")
    else:
        lines = [f"paired with {name}; {name} may now log in here to hand work over"]
    emit(args, data, "\n".join(lines))
    return 0


def cmd_doctor(args, runner: Runner) -> int:
    cfg = doctor.load_config()
    checks = doctor.run_checks(cfg, runner, peers=not args.offline)
    ok = doctor.healthy(checks)
    emit(args, {"healthy": ok, "checks": checks}, doctor.summary(checks))
    return 0 if ok else 1


def widen_path(extra_path: List[str]) -> None:
    """SleepWatcher, launchd and SSH start us with a bare PATH: add Homebrew, ~/.local/bin, etc."""
    home = str(Path.home())
    current = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(":")
    extra = [p.replace("$HOME", home) for p in extra_path]
    os.environ["PATH"] = ":".join(extra + [p for p in current if p not in extra])


def run(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    widen_path(doctor.load_config().extra_path if Config.path().exists() else list(DEFAULT_EXTRA_PATH))
    if args.command == "init":
        return cmd_init(args)
    if args.command == "setup":
        return cmd_setup(args, Runner(dry_run=args.dry_run, verbose=args.verbose))
    if args.command == "doctor":
        return cmd_doctor(args, Runner(dry_run=args.dry_run, verbose=args.verbose))
    if args.command == "onboard":
        from nodehop import onboard

        runner = Runner(dry_run=args.dry_run, verbose=args.verbose)
        if args.json or not ui.interactive():
            print(json.dumps(onboard.plan(runner, skip=args.skip), indent=2))
            return 0
        return onboard_wizard(runner)
    if args.command == "config":
        return cmd_config(args)
    if args.command == "uninstall":
        return cmd_uninstall(args)
    if args.command == "discover":
        peers = pairing.tailnet_peers(Runner(dry_run=args.dry_run, verbose=args.verbose))
        text = "\n".join(f"{p['name']:<28} {p['host']:<45} {p['os']:<8} {'online' if p['online'] else 'offline'}" for p in peers)
        emit(args, {"tailscale": bool(peers), "peers": peers}, text or "no Tailscale peers found (is Tailscale running?)")
        return 0
    if args.command == "deploy":
        runner = Runner(dry_run=args.dry_run, verbose=args.verbose)
        cfg = Config.load()
        report = deploy.deploy(cfg, runner, args.destination, name=args.name,
                               interactive=ui.interactive() and not args.json, hooks=not args.no_hooks)
        if args.json:
            print(json.dumps(report, indent=2))
            return 0 if report.get("this_to_peer") or report.get("dry_run") else 1
        return show_deploy(report, cfg) if not report.get("dry_run") else 0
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
    if args.command in ("on", "off"):
        return cmd_on_off(args, cfg, runner)
    if args.command == "invite":
        return cmd_invite(args, cfg, runner)
    if args.command == "pair":
        return cmd_pair(args, cfg, runner)
    hop = NodeHop(cfg, runner)
    c = args.command
    if c == "prepare":
        print(json.dumps(hop.prepare(args.project, args.module, args.origin_path, args.origin_home)))
        return 0
    if c == "status":
        return cmd_status(hop)
    if c == "start":
        hop.start(args.project, resume=args.resume)
        print(f"attach with: nodehop attach {args.project}")
        return 0
    if c == "attach":
        session = f"nh-{cfg.project(args.project).name}"
        os.execvp("tmux", tmux_argv("attach", "-t", f"={session}"))
    if c == "stop":
        hop.stop(args.project)
        return 0
    if c == "handoff":
        names = args.projects or hop.owned_here()
        done = hop.handoff(names, cfg.target(args.to), reason=args.reason, force=args.force)
        return 0 if len(done) == len(names) else 1
    if c == "pull":
        names = args.projects or hop.away_from_home()
        if not names:
            print("nothing to bring back")
            return 0
        done = hop.pull(names)
        return 0 if len(done) == len(names) else 1
    if c == "resolve":
        return cmd_resolve(args, hop)
    if c == "gui-ask":
        from nodehop import gui

        keep = gui.linux_choose(hop.conflict_report(args.project))
        if keep:
            hop.resolve(args.project, keep)
            gui.notify(args.project, f"Kept {'the other machine' if keep == 'there' else 'this machine'}'s version")
        return 0
    if c == "pause":
        hop.pause(args.project)
        return 0
    if c == "progress":
        print(json.dumps(hop.progress(args.project, args.since)))
        return 0
    if c == "heartbeat":
        hop.heartbeat(args.origin, json.loads(args.meta))
        return 0
    if c == "claims":
        print(json.dumps(hop.claims()))
        return 0
    if c == "abandon":
        hop.abandon(args.project, args.to)
        return 0
    if c == "release":
        print(json.dumps(hop.release(args.project, args.to)))
        return 0
    if c == "released":
        hop.released(args.project, args.to)
        return 0
    if c == "sync":
        import signal as _signal

        def _stop(signum, frame):  # preempted by a sleep handoff: abort the copy, release the lock
            raise SystemExit(0)

        _signal.signal(_signal.SIGTERM, _stop)
        hop.sync(cfg.target(args.to))
        return 0
    if c == "watch":
        hop.watch(once=args.once)
        return 0
    if c in ("on-sleep", "on-wake"):
        started = time.monotonic()
        runner.log(f"{c}: start")
        done = hop.on_sleep() if c == "on-sleep" else hop.on_wake()
        runner.log(f"{c}: done in {time.monotonic() - started:.1f}s ({', '.join(done) or 'nothing to move'})")
        return 0
    if c == "receive":
        hop.receive(args.project, args.origin, json.loads(args.meta))
        return 0
    if c == "install-hooks":
        exe = shutil.which("nodehop") or os.path.abspath(sys.argv[0])
        written, todo = hooks.install(exe, cfg.machine == cfg.primary, cfg.extra_path, args.sync_interval)
        ran, left = hooks.apply(todo, runner) if args.apply else ([], todo)
        if args.json:
            print(json.dumps({"written": written, "ran": ran, "left": left, "ok": all(r["ok"] for r in ran)}))
            return 0 if all(r["ok"] for r in ran) else 1
        print("wrote:\n  " + "\n  ".join(written))
        for r in ran:
            print(("ran: " if r["ok"] else "FAILED: ") + r["command"] + ("" if r["ok"] else f"\n  {r['output']}"))
        if left:
            print(("still to run (needs an administrator):" if args.apply else "now run:") + "\n  " + "\n  ".join(left))
        return 0 if all(r["ok"] for r in ran) else 1
    raise AssertionError(c)


def main(argv: Optional[List[str]] = None) -> int:
    try:
        return run(argv)
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130
    except (ConfigError, KeyError, ValueError, RuntimeError, CommandError, TimeoutError, deploy.DeployError) as exc:
        print(f"nodehop: {exc}", file=sys.stderr)
        return 1
