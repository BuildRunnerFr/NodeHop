"""Pairing two machines with a copy-paste token, so an agent can do it unattended.

Machine A runs `nodehop invite` (or `nodehop setup`) and gets a token holding
its name, SSH user, the host names it may be reached at and NodeHop's public
key. Machine B runs `nodehop pair <token>`: it authorizes A's key in
~/.ssh/authorized_keys, records A as a peer and prints its own token, which A
pairs with in turn. Only public keys travel; no password is ever involved.
"""

from __future__ import annotations

import base64
import getpass
import json
import socket
from pathlib import Path
from typing import Callable, List, Optional

from nodehop import __version__
from nodehop.config import Config, ConfigError, Peer
from nodehop.runner import Runner

TOKEN_PREFIX = "nodehop1:"
KEY_TAG = "nodehop-peer:"


# ---- keys -------------------------------------------------------------------
def ensure_key(cfg: Config, runner: Runner) -> Path:
    """Create NodeHop's own SSH key (no passphrase: it must work unattended at sleep time)."""
    key = cfg.ssh_key_path()
    if key.exists():
        return key
    runner.run(["mkdir", "-p", str(key.parent)])
    runner.run(["chmod", "700", str(key.parent)])
    runner.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"nodehop-{cfg.machine}", "-f", str(key)])
    return key


def public_key(cfg: Config) -> str:
    pub = Path(str(cfg.ssh_key_path()) + ".pub")
    if not pub.exists():
        raise ConfigError(f"no public key at {pub}: run `nodehop setup` first")
    parts = pub.read_text().split()
    return " ".join(parts[:2])  # type and key, without the comment


def authorized_keys_path() -> Path:
    return Path.home() / ".ssh" / "authorized_keys"


def authorize(peer: str, pubkey: str, dry_run: bool = False, path: Optional[Path] = None) -> bool:
    """Let `peer` log in here with `pubkey`. Idempotent; returns True if the file changed."""
    path = path or authorized_keys_path()
    kind_and_key = " ".join(pubkey.split()[:2])
    if len(kind_and_key.split()) != 2 or not kind_and_key.startswith(("ssh-", "ecdsa-")):
        raise ConfigError("the token holds no valid public key")
    # `restrict`: no port, agent or X11 forwarding, no terminal, no ~/.ssh/rc. NodeHop only runs
    # non-interactive commands (nodehop, rsync, tmux), so it needs none of them.
    line = f"restrict {kind_and_key} {KEY_TAG}{peer}"
    existing = path.read_text().splitlines() if path.exists() else []
    # Drop older copies of this key: tagged ones, and the untagged copy `ssh-copy-id` leaves.
    new = [
        l for l in existing
        if not l.endswith(f" {KEY_TAG}{peer}")
        and not (l.startswith(kind_and_key + " nodehop-") or l == kind_and_key)  # left by ssh-copy-id
    ] + [line]
    if new == existing:
        return False
    if dry_run:
        return True
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text("\n".join(new) + "\n")
    path.chmod(0o600)
    return True


def revoke(peer: str, dry_run: bool = False, path: Optional[Path] = None) -> bool:
    path = path or authorized_keys_path()
    if not path.exists():
        return False
    lines = path.read_text().splitlines()
    kept = [l for l in lines if not l.endswith(f" {KEY_TAG}{peer}")]
    if len(kept) == len(lines):
        return False
    if not dry_run:
        path.write_text("\n".join(kept) + ("\n" if kept else ""))
    return True


def is_authorized(peer: str, path: Optional[Path] = None) -> bool:
    path = path or authorized_keys_path()
    return path.exists() and any(l.endswith(f" {KEY_TAG}{peer}") for l in path.read_text().splitlines())


# ---- how this machine can be reached ----------------------------------------
TAILSCALE_APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def tailscale_status(runner: Runner) -> Optional[dict]:
    """`tailscale status --json`, from the PATH or the macOS app; None if not running."""
    for exe in ("tailscale", TAILSCALE_APP_CLI):
        if exe.startswith("/") and not Path(exe).exists():
            continue
        result = runner.run([exe, "status", "--json"], check=False, timeout=10, mutating=False)
        if result.returncode != 0:
            continue
        try:
            data = json.loads(result.stdout)
        except ValueError:
            continue
        if data.get("BackendState") == "Running":
            return data
    return None


def tailnet_peers(runner: Runner) -> List[dict]:
    """Other machines on the tailnet: [{name, host, os, online}], online ones first."""
    data = tailscale_status(runner) or {}
    peers = []
    for p in (data.get("Peer") or {}).values():
        host = (p.get("DNSName") or "").rstrip(".")
        if host:
            peers.append({"name": p.get("HostName") or host, "host": host, "os": p.get("OS", ""), "online": bool(p.get("Online"))})
    return sorted(peers, key=lambda p: (not p["online"], p["os"] != "macOS", p["name"].lower()))


def local_hosts(runner: Runner) -> List[str]:
    """Names other machines may reach this one at, best first."""
    hosts: List[str] = []
    ts = tailscale_status(runner)
    if ts:
        dns = (ts.get("Self") or {}).get("DNSName", "").rstrip(".")
        if dns:
            hosts.append(dns)
    local = runner.run(["scutil", "--get", "LocalHostName"], check=False, timeout=10, mutating=False)
    if local.returncode == 0 and local.stdout.strip():
        hosts.append(local.stdout.strip() + ".local")
    name = socket.gethostname()
    if name:
        hosts.append(name)
    seen = set()
    return [h for h in hosts if not (h in seen or seen.add(h))]


def suggested_name(raw: str) -> str:
    """'Mac mini de Alice' / 'mac-mini-de-alice.tail1.ts.net' -> 'mac-mini-de-alice'."""
    base = raw.split(".")[0].lower()
    return "-".join(w for w in "".join(c if c.isalnum() else " " for c in base).split()) or "machine"


def tcp_open(host: str, port: int = 22, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pick_host(hosts: List[str], probe: Optional[Callable[[str], bool]] = None) -> Optional[str]:
    probe = probe or tcp_open
    for host in hosts:
        if probe(host):
            return host
    return None


# ---- tokens -----------------------------------------------------------------------
def make_token(cfg: Config, hosts: List[str]) -> str:
    info = {
        "name": cfg.machine,
        "user": getpass.getuser(),
        "hosts": hosts,
        "key": public_key(cfg),
        "primary": cfg.primary == cfg.machine,
        "version": __version__,
    }
    raw = json.dumps(info, separators=(",", ":")).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def parse_token(token: str) -> dict:
    token = token.strip()
    if not token.startswith(TOKEN_PREFIX):
        raise ConfigError("not a NodeHop token (it should start with 'nodehop1:')")
    body = token[len(TOKEN_PREFIX):]
    try:
        info = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError as exc:
        raise ConfigError(f"damaged token: {exc}") from exc
    for field in ("name", "user", "hosts", "key"):
        if not info.get(field):
            raise ConfigError(f"damaged token: missing {field}")
    # These end up in ssh commands and in authorized_keys: one line of plain text each.
    # Only a machine's name may hold a space ("Mac mini").
    for field, value in (("name", info["name"]), ("user", info["user"]), *(("host", h) for h in info["hosts"])):
        if (not isinstance(value, str) or value.startswith("-") or not value.isprintable()
                or (" " in value and field != "name")):
            raise ConfigError(f"damaged token: {value!r} cannot be a {field}")
    return info


# ---- pairing itself ---------------------------------------------------------------
def pair_with(cfg: Config, info: dict, host: Optional[str] = None, default: bool = False, dry_run: bool = False) -> dict:
    """Record the machine described by `info` (a parsed token) as a peer.

    The always-on machine also authorizes the other's key, since the primary
    connects to it. The primary authorizes nobody: it only makes outgoing
    connections, so it needs no SSH server and lets no one in.
    Does not save the config: the caller does (and skips it in dry-run).
    """
    name = info["name"]
    if name == cfg.machine:
        raise ConfigError("that token is this machine's own: pair with it on the OTHER machine")
    if info.get("primary") and cfg.primary != cfg.machine:
        cfg.primary = name
    changed = False
    if cfg.primary != cfg.machine:
        changed = authorize(name, info["key"], dry_run=dry_run)
    host = host or pick_host(info["hosts"]) or info["hosts"][0]
    cfg.peers[name] = Peer(name=name, host=host, user=info["user"])
    if default or (cfg.primary == cfg.machine and not cfg.default_target):
        cfg.default_target = name
    return {"peer": name, "host": host, "user": info["user"], "authorized_here": cfg.primary != cfg.machine, "authorized_changed": changed}
