# NodeHop — guide for AI agents working on this repository

> **Asked to install or configure NodeHop rather than develop it?** This file is
> not for you: follow [AGENT_SETUP.md](AGENT_SETUP.md).

## What it is

NodeHop hands running work (Claude Code sessions, long commands such as
training jobs) from one machine to another. When the laptop (the *primary*)
goes to sleep, its agents are stopped, copied to an always-on *server*, and
resumed there with the same conversation; when the laptop wakes up, it takes
the work back. macOS and Linux, any mix. Python 3.9+, standard library only.

## Design decisions (keep them unless there is a strong reason)

- **Handoff, not live migration**: stop → copy state → restart on the other side.
- **Only the primary opens connections.** It pushes work at sleep and pulls it
  back at wake-up, so it needs no SSH server and authorizes no key. Only the
  server runs an SSH server.
- **Standard library only**, Python 3.9 compatible (no `match`, no `X | Y`
  outside annotations). System tools: `ssh`, `rsync`, `tmux`, the agent.
- **No passwords, ever.** NodeHop has its own SSH key (`~/.ssh/nodehop_ed25519`);
  the person types a password only into `ssh-copy-id`, once.
- **Paths may differ between machines.** Before copying, the sender asks the
  receiver where it keeps the project (`nodehop prepare`). Claude Code session
  files go through an inbox, then `receive` copies them under the local encoded
  path and rewrites values stored under `cwd` keys only (never message content:
  some blocks are signed).
- **Agents run in NodeHop's own tmux server** (`tmux -L nodehop`). On macOS it
  is started by a LaunchAgent in the graphical session, because processes
  started over SSH cannot read the login keychain (Claude Code then reports
  "Not logged in"). On Linux, sessions start in a `systemd-run --user --scope`.
- **Opt-in per project** (`nodehop on` / `off`): only active projects are
  pre-synced, handed off and covered by the fallback.
- **Transfers are all-or-nothing**: `rsync --delay-updates --delete-after`. A cut
  transfer must never damage the copy already on the other side.
- **The person decides conflicts.** If both agents kept working in parallel,
  NodeHop pauses the server's and asks (window or `nodehop resolve`).

## Flows

```
lid closes → SleepWatcher (macOS) / systemd system-sleep (Linux) → nodehop on-sleep
  for each active project owned here (budget: sleep_budget_seconds, ~22 s):
    stop agent (Claude Code: Ctrl-C until it quits; command: one Ctrl-C, wait for its checkpoint)
    nodehop prepare (remote) → where the project lives there + inbox
    rsync project + session payload (all-or-nothing)
    nodehop receive (remote) → put session in place, resume (prompt only if it was working)
  too slow → the server resumes from its last complete pre-sync copy instead

lid opens → nodehop on-wake (retries ~2 min) and every `nodehop sync` (30 s):
  reconcile: did the server take over while we were silent?
     our agent is dead → server's version comes back (ours kept in backups/)
     our agent is alive → conflict: pause the server's agent, ask the person
  pull back what left at sleep: release (remote) → rsync back → released (remote)

nodehop sync (primary, every 30 s): heartbeat; full copy every presync_seconds (300)
nodehop watch (server): no heartbeat for failover_minutes (2) → resume, from the
  last copy, the projects whose agent was working
```

## Code map

| File | Role |
| --- | --- |
| `nodehop/cli.py` | argparse, every command, output formatting |
| `nodehop/core.py` | `NodeHop`: handoff, prepare/receive, pull/release, sync/heartbeat, fallback, reconcile/resolve |
| `nodehop/config.py` | `Config`, `Peer`, `Project` (JSON in `~/.config/nodehop/config.json`, `NODEHOP_HOME` overrides) |
| `nodehop/state.py` | `state.json` (owner/origin per project) with read-modify-write under a lock; the process lock (a sleep handoff preempts a running sync) |
| `nodehop/runner.py` | every system command goes through `Runner.run` (logging, dry-run, tests) |
| `nodehop/transport.py` | SSH and rsync; quoting safe for zsh on the remote side |
| `nodehop/modules/` | one module per kind of work: `claude_code.py` and `codex.py` (session files, path rewrite, trust, busy detection from the tmux screen, progress), `command.py` (any long command) |
| `nodehop/train.py` | helpers for training scripts: clean stop, atomic checkpoints, `batch_plan`, progress |
| `nodehop/pairing.py` | key, tokens, `authorized_keys`, Tailscale discovery |
| `nodehop/deploy.py` | install + set up + pair the other machine over SSH |
| `nodehop/onboard.py` | guided setup as a sequence of steps (questions + command) |
| `nodehop/doctor.py` | checks with a status and a fix |
| `nodehop/uninstall.py` | removes everything NodeHop added, on the paired machines first with `--everywhere` |
| `nodehop/hooks.py`, `nodehop/system.py` | background jobs and macOS/Linux differences |
| `nodehop/gui.py`, `nodehop/icon.py`, `nodehop/ui.py` | desktop notification + conflict window, logo, terminal UI |
| `tests/test_nodehop.py` | unittest suite with a `FakeRunner` (no network, no tmux, no GUI) |

## Working on it

```sh
python3 -m unittest discover -s tests -v
```

- Every system command goes through `Runner.run`; pass `mutating=False` for a
  read-only probe (it still runs in dry-run).
- Every state change goes through `NodeHop._record` (respects dry-run).
- A new kind of work = a `Module` subclass registered in
  `nodehop/modules/__init__.py`, with `FakeRunner` tests.
- Tests must not open windows: `nodehop.core.gui` is mocked in `Base`.
- Keep user-facing text in English; the CLI offers `--json` wherever an agent
  may need to read the result.
- Personal context (your machines, accounts, test journal) belongs in
  `CLAUDE.local.md`, which git ignores.

## Lessons learned the hard way

- macOS gives the sleep hook about 30 s, and the network may be slow (Tailscale
  over the internet): never assume a big transfer fits.
- `rsync --delete` removes the old files first: a cut transfer then leaves
  nothing usable. Hence `--delay-updates --delete-after`.
- Several NodeHop processes write `state.json` (sync, on-wake, commands over
  SSH): always read-modify-write under the lock.
- A long-running watcher must reload the config: projects are registered by
  other processes.
- Claude Code: asks "Do you trust this folder?" in a new folder (trust is
  carried over from `~/.claude.json`); quits only after a Ctrl-C to interrupt
  plus two more; announcements may pop up in a resumed session; until it has
  been opened once interactively (`hasCompletedOnboarding` in `~/.claude.json`),
  it shows welcome screens that block a resumed agent (`claude auth login` alone
  does not set it): `doctor` checks it.
- The remote shell may be zsh: an argument starting with `=` or `~` gets
  expanded unless quoted.
- rsync 3.2.4+ escapes remote paths itself, older rsync and macOS's openrsync do
  not: NodeHop quotes them and sets `RSYNC_OLD_ARGS=1` so one form works everywhere.
- tmux turns `.` and `:` into `_` in session names and reads them as separators
  in a target: session names go through `session_key`, never the bare project name.
- `locked()` is not re-entrant (a second `flock` in the same process waits for
  the first): never call `pull` or `handoff` while holding it.
- `ssh-copy-id` can wrongly decide a key is installed when ssh-agent offers
  another one: use `-f`.
- AppleScript reserves words such as `kind`; the macOS window is written in
  JavaScript for Automation instead.
- Claude Code's `~/.claude/projects` layout and `~/.claude.json` are not public
  APIs and may change.
- Codex files sessions by date (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`,
  first line `session_meta` with `cwd`), keeps an index in SQLite, yet
  `codex resume <id>` finds a copied rollout in a fresh CODEX_HOME. `codex exec`
  reads stdin when it is not a terminal: give it `</dev/null` over SSH. An old
  Codex CLI may not support the models of a ChatGPT account.

## Known limitations

- Windows is not targeted.
- Session files are adapted, not translated: older messages still mention the
  old path (the resume prompt gives the new one).
- On slow links, the server may resume from a copy up to `presync_seconds` old.
- Linux servers were checked on an Ubuntu VM (deploy, a Claude Code agent and a
  training job handed off mid-task and back, systemd scope and fallback
  service); a Linux primary going to sleep and the Linux conflict window are not.
