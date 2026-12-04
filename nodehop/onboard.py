"""`nodehop onboard`: from nothing to working, one step at a time.

It looks at what is already done on this machine and returns the next step:
the questions to ask the person (with choices and defaults) and the command
to run once they answered. An agent loops on `nodehop onboard --json` until
`complete` is true; a person runs `nodehop onboard` in a terminal and gets the
same steps as an interactive wizard.

Steps: this machine (name, role) → the other machine (install and pair over
SSH) → background jobs → projects to protect → unattended agents → check.
"""

from __future__ import annotations

import getpass
import shlex
import socket
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from nodehop import doctor, pairing
from nodehop.config import Config
from nodehop.runner import Runner


def _q(qid: str, ask: str, default: Optional[str] = None, choices: Optional[List[dict]] = None,
       when: Optional[Dict[str, str]] = None, optional: bool = False) -> dict:
    q = {"id": qid, "ask": ask}
    if default is not None:
        q["default"] = default
    if choices:
        q["choices"] = choices
    if when:
        q["when"] = when  # only ask if an earlier answer has this value
    if optional:
        q["optional"] = True
    return q


def _computer_name(runner: Runner) -> str:
    name = runner.run(["scutil", "--get", "ComputerName"], check=False, mutating=False).stdout.strip()
    return pairing.suggested_name(name or socket.gethostname() or "machine")


def _ok(checks: List[dict], cid: str) -> bool:
    return any(c["id"] == cid and c["status"] == "ok" for c in checks)


def plan(runner: Runner, cfg: Optional[Config] = None, checks: Optional[List[dict]] = None,
         skip: Sequence[str] = ()) -> dict:
    cfg = cfg if cfg is not None else doctor.load_config()
    steps: List[dict] = []
    nxt: Optional[dict] = None

    def step(sid: str, title: str, done: bool, todo: Optional[Callable[[], dict]] = None, person: bool = False) -> None:
        nonlocal nxt
        status = "done" if done else "skipped" if sid in skip else ("needs-person" if person else "todo")
        steps.append({"id": sid, "title": title, "status": status})
        if status in ("todo", "needs-person") and nxt is None and todo is not None:
            nxt = dict(todo(), id=sid, title=title)

    # 1. this machine ---------------------------------------------------------------
    step("machine", "Set up this machine", cfg is not None, lambda: {
        "why": "NodeHop needs a name and a role for this machine.",
        "questions": [
            _q("role", "Is this the machine you work on and close (primary), or the always-on machine "
                       "that takes over (server)?", "primary",
               [{"value": "primary", "label": "Primary: the Mac I work on (usually a laptop)"},
                {"value": "server", "label": "Server: always on (a Mac mini or a Linux server), takes over "
                                            "while the laptop sleeps"}]),
            _q("name", "Short name for this machine?", _computer_name(runner)),
        ],
        "command": "nodehop setup --name {name} {role_flag} --json",
        "fill": {"role_flag": {"role=primary": "--primary", "role=server": ""}},
    })
    if cfg is None:
        return _result(steps, nxt)

    is_primary = cfg.primary == cfg.machine
    checks = checks if checks is not None else doctor.run_checks(cfg, runner, peers=False)

    # 2. the other machine -------------------------------------------------------------
    def pair_step() -> dict:
        peers = pairing.tailnet_peers(runner)
        choices = [{"value": p["host"], "label": f"{p['name']} ({p['host']}, {p['os'] or '?'}, "
                                                  f"{'online' if p['online'] else 'offline'})"} for p in peers]
        other = "server (always on)" if is_primary else "primary (the laptop)"
        return {
            "why": f"NodeHop installs itself on the {other} over SSH and pairs both machines. "
                   + ("" if is_primary else "Running this from the primary is better: it connects to the server, "
                                            "never the reverse."),
            "questions": [
                _q("host", f"Which machine is the {other}? (a Tailscale name, host name or IP)",
                   choices[0]["value"] if choices else None, choices or None),
                _q("user", "Your user name on that machine?", getpass.getuser()),
                _q("other_name", "Short name for that machine?", None),
            ],
            "command": "nodehop deploy {user}@{host} --name {other_name} --json",
            "defaults_from": {"other_name": "host"},
            "if_it_fails": "If it says there is no SSH access yet, the person runs once, in their own terminal: "
                           f"ssh-copy-id -i {cfg.ssh_key_path()}.pub USER@HOST (they type that machine's password; "
                           "never type it for them). If the SSH server is off there, give them the `fix` it prints.",
        }
    step("pair", "Install NodeHop on the other machine and pair them", bool(cfg.peers), pair_step)

    # 3. background jobs here --------------------------------------------------------------
    if is_primary:
        hooks_done = _ok(checks, "lid-hooks") and _ok(checks, "pre-sync")
        why = ("Closing the lid must hand work off, opening it must bring it back, and a pre-sync keeps the "
               "server's copy fresh. On macOS this installs SleepWatcher with Homebrew.")
    else:
        hooks_done = _ok(checks, "fallback")
        why = "The server takes over if the primary disappears without going to sleep."
    step("hooks", "Install the background jobs", hooks_done, lambda: {
        "why": why,
        "questions": [_q("go", "Install them now?", "yes", [{"value": "yes", "label": "Yes"},
                                                            {"value": "no", "label": "Not now"}])],
        "command": "nodehop install-hooks --apply --json",
        "skip_if": {"go": "no"},
        "then": "Any command listed under `left` needs an administrator: give it to the person.",
    })

    # 4. projects ---------------------------------------------------------------------
    if is_primary:
        active = [n for n, p in cfg.projects.items() if p.active]
        step("projects", "Choose a project to protect", bool(active), lambda: {
            "why": "Only the projects you switch on are copied, handed off and covered by the fallback.",
            "questions": [
                _q("path", "Which project folder should NodeHop protect? (you can add more later with "
                           "`nodehop on <folder>`)", str(Path.cwd()) if _looks_like_project(Path.cwd()) else None),
                _q("kind", "What runs in it?", "claude",
                   [{"value": "claude", "label": "Claude Code (resumed with its conversation)"},
                    {"value": "codex", "label": "Codex (resumed with its conversation)"},
                    {"value": "command", "label": "A long command, e.g. a training script"}]),
                _q("command_line", "Which command? (e.g. .venv/bin/python train.py)", None,
                   when={"kind": "command"}),
            ],
            "command": "nodehop on {path} {command_flag}",
            "fill": {"command_flag": {"kind=claude": "--agent claude", "kind=codex": "--agent codex",
                                      "kind=command": "--command {command_line}"}},
        })

        # 5. agents with nobody in front of them ------------------------------------------
        unattended = cfg.unattended is not None or "--permission-mode" in " ".join(cfg.claude_args)
        step("unattended", "Agents resumed with nobody there", unattended, lambda: {
            "why": "A resumed agent that stops on a permission prompt waits until someone answers.",
            "questions": [
                _q("mode", "When NodeHop resumes an agent on the other machine with nobody there, how may it "
                           "handle permission prompts?", "auto",
                   [{"value": "auto", "label": "Auto mode (recommended): Claude Code's auto mode decides by itself, "
                                             "so the work never stalls; Codex runs sandboxed to the project"},
                    {"value": "acceptEdits", "label": "Accept file edits only: anything else waits for you"},
                    {"value": "default", "label": "Ask as usual: the agent waits for you"}]),
                _q("remote", "Also make NodeHop's Claude Code sessions visible in the Claude app (Remote Control), "
                             "to follow them and answer from your phone?", "yes",
                   [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]),
            ],
            "command": "nodehop config set unattended {mode} && nodehop config set remote_control {remote_bool}",
            "fill": {"remote_bool": {"remote=yes": "true", "remote=no": "false"}},
        })

    # 6. check --------------------------------------------------------------------------
    healthy = doctor.healthy(checks) and bool(cfg.peers)
    step("check", "Final check", healthy, lambda: {
        "why": "Everything should be green on this machine.",
        "questions": [],
        "command": "nodehop doctor --json",
        "then": "Relay every `fail` with its `fix` to the person.",
    }, person=not healthy and any(c["status"] == "fail" for c in checks))
    return _result(steps, nxt, cfg, is_primary)


def _looks_like_project(path: Path) -> bool:
    markers = (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "CLAUDE.md", "README.md")
    return path != Path.home() and len(path.parts) > 3 and any((path / m).exists() for m in markers)


def _result(steps: List[dict], nxt: Optional[dict], cfg: Optional[Config] = None, is_primary: bool = False) -> dict:
    complete = all(s["status"] in ("done", "skipped") for s in steps)
    out = {"complete": complete, "steps": steps, "next": nxt}
    if complete and cfg is not None:
        out["summary"] = (
            [f"{cfg.machine} is the primary; work goes to {', '.join(cfg.peers)} when the lid closes and comes "
             "back when it opens.",
             "Daily use: `nodehop on` in a project folder, `nodehop start <project>`, `nodehop status`, "
             "`nodehop attach <project>`; if two agents ever work in parallel, a window asks which to keep."]
            if is_primary else
            [f"{cfg.machine} is a server for {cfg.primary}: nothing to do here day to day."]
        )
    return out


def fill_command(step: dict, answers: Dict[str, str]) -> Optional[str]:
    """Turn a step's command template and the person's answers into the command to run (None = skipped)."""
    for qid, value in (step.get("skip_if") or {}).items():
        if answers.get(qid) == value:
            return None
    values = {k: shlex.quote(v) for k, v in answers.items() if v}
    for target, source in (step.get("defaults_from") or {}).items():
        if not answers.get(target) and answers.get(source):
            values[target] = shlex.quote(pairing.suggested_name(answers[source]))
    for field, mapping in (step.get("fill") or {}).items():
        chosen = ""
        for key, text in mapping.items():
            if "=" in key:
                qid, val = key.split("=", 1)
                if answers.get(qid) == val:
                    chosen = text
        values[field] = chosen.format(**values) if chosen else ""
    return " ".join(step["command"].format(**values).split())
