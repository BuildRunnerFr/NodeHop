"""`nodehop deploy user@host`: set up the other machine from this one, over SSH.

One agent (or one person) on one machine is enough: as soon as this machine
can open an SSH session on the other one, NodeHop copies itself there,
installs itself, runs `setup` there and pairs the two machines. No token has
to be carried by hand. Run it from the primary: the other machine must accept
SSH, the primary never has to.

The very first SSH access is the only human step. If NodeHop's key is not
accepted yet, an interactive run offers `ssh-copy-id`: the password is typed
by the person into ssh itself, never seen or stored by NodeHop.
"""

from __future__ import annotations

import getpass
import json
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Optional, Tuple

import nodehop
from nodehop import pairing
from nodehop.config import Config, ConfigError, Peer
from nodehop.runner import Runner
from nodehop.transport import SSHTransport

REMOTE_SRC = ".local/share/nodehop-src"  # relative to the remote home folder

MINIMAL_PYPROJECT = f"""[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "nodehop"
version = "{nodehop.__version__}"
requires-python = ">=3.9"
dependencies = []

[project.scripts]
nodehop = "nodehop.cli:main"

[tool.setuptools.packages.find]
include = ["nodehop*"]
"""

# Used when pipx is missing on the other machine: runs NodeHop straight from the copied source.
WRAPPER = """#!/bin/sh
DIR="$HOME/.local/share/nodehop-src"
PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m nodehop "$@"
"""

INSTALL_SCRIPT = (
    f'if command -v pipx >/dev/null 2>&1 && pipx install --force "$HOME/{REMOTE_SRC}" >/dev/null 2>&1; '
    f"then echo pipx; "
    f'else mkdir -p "$HOME/.local/bin" && cp "$HOME/{REMOTE_SRC}/bin/nodehop" "$HOME/.local/bin/nodehop" '
    f'&& chmod +x "$HOME/.local/bin/nodehop" && echo wrapper; fi'
)


class DeployError(Exception):
    pass


def split_destination(destination: str) -> Tuple[str, str, Optional[int]]:
    """user@host[:port] -> (user, host, port). The user defaults to this machine's."""
    if "@" in destination:
        user, host = destination.split("@", 1)
    else:
        user, host = getpass.getuser(), destination
    port = None
    if host.count(":") == 1:  # host:port (a bare IPv6 address has several colons)
        host, raw = host.split(":")
        if not raw.isdigit():
            raise ConfigError(f"bad port in '{destination}'")
        port = int(raw)
    if not user or not host:
        raise ConfigError(f"bad destination '{destination}': expected user@host[:port]")
    return user, host, port


def make_bundle() -> Path:
    """A copy of this NodeHop, installable on the other machine."""
    pkg = Path(nodehop.__file__).resolve().parent
    out = Path(tempfile.mkdtemp(prefix="nodehop-bundle-"))
    shutil.copytree(pkg, out / "nodehop", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    repo_pyproject = pkg.parent / "pyproject.toml"
    if repo_pyproject.exists() and "nodehop" in repo_pyproject.read_text():
        shutil.copy(repo_pyproject, out / "pyproject.toml")
    else:
        (out / "pyproject.toml").write_text(MINIMAL_PYPROJECT)
    for extra in ("README.md", "LICENSE"):
        if (pkg.parent / extra).exists():
            shutil.copy(pkg.parent / extra, out / extra)
    (out / "bin").mkdir()
    (out / "bin" / "nodehop").write_text(WRAPPER)
    (out / "bin" / "nodehop").chmod(0o755)
    return out


def _json(result) -> dict:
    lines = [l for l in (result.stdout or "").strip().splitlines() if l.strip()]
    text = "\n".join(lines)
    start = text.find("{")
    if start < 0:
        raise DeployError(f"unexpected answer: {text or result.stderr}")
    return json.loads(text[start:])


def deploy(
    cfg: Config,
    runner: Runner,
    destination: str,
    name: Optional[str] = None,
    interactive: bool = False,
    say: Optional[Callable[[str], None]] = None,
    hooks: bool = True,
) -> dict:
    """Install, set up and pair the machine at `destination` (user@host) with this one."""
    say = say or runner.log
    user, host, port = split_destination(destination)
    peer = Peer(name=name or pairing.suggested_name(host), host=host, user=user, port=port)
    transport = SSHTransport(peer, runner, cfg.extra_path, ssh_key=cfg.ssh_key_path())
    report = {"peer": peer.name, "destination": peer.destination}

    # 1. SSH access ---------------------------------------------------------------
    say(f"Connecting to {peer.destination}…")
    if transport.remote(["true"], check=False, timeout=30, mutating=False).returncode != 0:
        pub = str(cfg.ssh_key_path()) + ".pub"
        if not interactive:
            raise DeployError(
                f"cannot open an SSH session on {peer.destination} without a password yet. "
                f"Ask the person to run, in a terminal:  ssh-copy-id -i {pub}{f' -p {port}' if port else ''} {peer.destination}  "
                f"(they type the password of '{user}' once), and to check that Remote Login is on there."
            )
        say(f"First contact: ssh will ask for {user}'s password on {host}, once (NodeHop never sees it).")
        runner.run(
            # -f: ssh-copy-id's own "already installed?" probe is fooled by keys in ssh-agent.
            ["ssh-copy-id", "-f", "-i", pub, *(["-p", str(port)] if port else []),
             "-o", "StrictHostKeyChecking=accept-new", peer.destination],
            check=False, timeout=300, interactive=True,
        )
        if transport.remote(["true"], check=False, timeout=30, mutating=False).returncode != 0:
            raise DeployError(
                f"still no SSH access to {peer.destination}. Check that Remote Login is on there "
                f"(System Settings > General > Sharing) and that the user name is right."
            )
    report["ssh"] = "ok"

    # 2. install NodeHop there ------------------------------------------------------
    say(f"Installing NodeHop {nodehop.__version__} on {peer.name}…")
    bundle = make_bundle()
    try:
        transport.push_dir(bundle, REMOTE_SRC, delete=True)
    finally:
        shutil.rmtree(bundle, ignore_errors=True)
    method = transport.remote(["sh", "-c", INSTALL_SCRIPT], timeout=600).stdout.strip() or "dry-run"
    report["install"] = method
    if not runner.dry_run:
        transport.nodehop("--version", mutating=False)

    # 3. setup there -------------------------------------------------------------------
    remote_primary = cfg.primary != cfg.machine
    probe = transport.nodehop("invite", "--json", check=False, mutating=False)
    if probe.returncode == 0 and not runner.dry_run:
        existing = _json(probe)["machine"]
        if existing != peer.name:
            say(f"{host} is already set up as '{existing}': keeping that name.")
            peer.name = existing
        args = ["setup", "--json"]
    else:
        args = ["setup", "--name", peer.name, "--json"]
    if remote_primary:
        args.append("--primary")
    say(f"Setting up {peer.name} as {'primary' if remote_primary else 'secondary'}…")
    remote_setup = transport.nodehop(*args, timeout=120)
    if runner.dry_run:
        report["dry_run"] = True
        return report
    remote = _json(remote_setup)
    report["remote_checks"] = remote.get("checks", [])

    # 4. pair both ways ---------------------------------------------------------------
    say("Pairing both machines…")
    info = pairing.parse_token(remote["token"])
    # The host that just worked; an existing default target is kept (adding a second server
    # must not silently change where work goes when the lid closes).
    pairing.pair_with(cfg, info, host=host)
    cfg.peers[info["name"]].port = port
    cfg.save()
    my_token = pairing.make_token(cfg, pairing.local_hosts(runner))
    transport.nodehop("pair", my_token, "--json", timeout=120)  # there: records us, authorizes our key
    report["peer_name"] = info["name"]
    report["this_to_peer"] = transport.is_up()

    # 5. its background job (the fallback watcher on a server; sleep hooks on a primary)
    if hooks:
        say(f"Installing the background job on {info['name']}…")
        result = transport.nodehop("install-hooks", "--apply", "--json", check=False, timeout=900)
        try:
            report["remote_hooks"] = _json(result)
        except (DeployError, ValueError):
            report["remote_hooks"] = {"ok": False, "left": [], "error": (result.stderr or result.stdout).strip()[-300:]}
    return report
