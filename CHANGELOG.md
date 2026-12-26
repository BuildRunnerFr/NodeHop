# Changelog

All notable changes to NodeHop. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- `nodehop attach` could not open a project whose name holds a dot or a colon
  (`example.com`): it still looked for the session name used before 0.2.1.
- A plain command that had failed still ended with `command finished (exit 0)`: the
  line now shows the command's own exit code.
- The other machine's version, fetched when a conflict is settled with "keep both",
  stayed on disk for ever: it now counts in `backups_keep` like every other backup,
  and its `WHY.txt` says where it comes from. Earlier versions named these folders
  `<project>-from-<machine>-<date>`; the ones left in `~/.config/nodehop/backups/`
  can be deleted by hand.
- Pairing tokens are checked more closely: a machine name, user or host that is not
  one line of plain text is refused with a clear message.

## [0.2.1] — 2026-12-05

Bugs found in a review before the public launch, and packaging.

### Fixed

- Two folders with the same name (`~/work/a/api`, `~/work/b/api`) no longer become
  one project, the second replacing the first on the server: `nodehop on` and
  `nodehop project add` refuse and ask for `--name`.
- A project whose name holds a dot or a colon (`example.com`) could not be stopped
  or handed off: tmux renames such sessions, and NodeHop looked for the old name.
- A project that cannot be copied (folder deleted, unreadable file) no longer keeps
  the laptop from telling the server it is alive: the others are still copied, the
  heartbeat is sent, and the sync reports which project failed. Before, the server
  started a fallback after 2 minutes although the laptop was awake.
- Paths with spaces or accents failed with rsync 3.2.4 and later (Homebrew's, any
  recent Linux): the quotes NodeHop adds for the remote shell ended up in the path.
- The first copy of a project to a machine whose folder already holds files (another
  clone, an unrelated folder of the same name) now keeps those files in a backup
  instead of replacing them.
- Pruning a project's backups also removed those of projects whose name starts the
  same way (`app` and `app-web`).
- A handoff whose answer got lost (the laptop fell asleep, the network dropped) is
  no longer taken for a failed one: the laptop asks the other machine before it
  restarts the agent here or sends the work again.
- `on-wake` and the 30 s sync could both settle the same fallback, leaving a project
  that neither machine would give back: they now decide one at a time, on fresh state.
- The agent briefed after "keep both" is pointed at the right conversation folder for
  Codex, and at none for a plain command.

### Changed

- Onboarding still asks whether to turn Remote Control on, but no longer preselects
  "yes": it stays off, as the README and SECURITY.md say, unless you answer yes.
  AGENT_SETUP.md tells agents to put the question to the person, never to answer it.
- Installation by hand from PyPI: `pipx install nodehop` (README, PyPI badge).
- The version is written in one place, `nodehop/__init__.py`; `pyproject.toml`
  reads it from there.
- Packaging follows the current standard for the license (an SPDX expression
  and `license-files`), which setuptools will require from February 2027.

## [0.2.0] — 2026-12-04

First version validated on real machines (a MacBook and a Mac mini over
Tailscale, and an Ubuntu 26.04 server), with Claude Code sessions and a
PyTorch training job.

### Added

- **Guided onboarding**: `nodehop onboard` asks a few questions (role, other
  machine, project to protect, unattended mode) and does the rest; agents drive
  the same steps with `nodehop onboard --json`. See [AGENT_SETUP.md](AGENT_SETUP.md).
- **One-machine setup**: `nodehop deploy user@host` installs NodeHop on the other
  machine over SSH, sets it up with the opposite role, pairs both machines and
  installs its background job.
- **Pairing without passwords**: NodeHop's own SSH key, `nodehop invite` /
  `nodehop pair` tokens (public key only), Tailscale discovery (`nodehop discover`).
- **`nodehop doctor`**: every check with a status and a fix, `--json` for agents.
- **Paths may differ between machines**: each machine keeps a project where it
  likes; Claude Code session files are moved and their `cwd` rewritten.
- **The laptop needs no SSH server**: it pushes work at sleep and pulls it back
  at wake-up; only the always-on machine accepts connections.
- **Linux servers**: the always-on machine can be a Linux box, headless
  included (agents kept alive in a systemd user scope, fallback watcher as a
  systemd user service). A Linux primary works too (systemd sleep hook) but is
  less tested.
- **Opt-in per project**: `nodehop on` / `nodehop off`.
- **Fallback**: the laptop sends a heartbeat every 30 s and a copy every 5 min;
  if it goes silent without going to sleep, the server resumes the work in
  progress after 2 minutes.
- **Two agents in parallel**: the server's agent is paused and you choose which
  version to keep, in a native window (macOS, with NodeHop's logo), a
  notification with buttons (Linux), or `nodehop resolve`. The other version is
  always saved in a backup.
- **Training jobs and any long command**: `nodehop on --command "…"` and the
  `nodehop.train` helpers (clean stop on Ctrl-C, atomic checkpoints, a batch
  plan that fits each machine's memory with gradient accumulation). Example:
  [examples/train_relay.py](examples/train_relay.py).
- **Codex**: Codex CLI sessions travel like Claude Code's (`nodehop on --agent
  codex`): only this project's rollout files are sent, placed in the same dated
  folder on the other machine with their paths rewritten; folder trust is
  carried over; `doctor` checks that Codex is installed and signed in where a
  project needs it. `unattended` covers both agents.
- **Unattended agents**: `unattended` = `auto` (recommended by the onboarding)
  starts resumed Claude Code sessions in auto mode, so a permission prompt no
  longer stalls the work; `remote_control` shows NodeHop's sessions in the Claude
  app to follow and answer them from anywhere.
- `nodehop uninstall [--everywhere]`: removes everything NodeHop added (jobs,
  app, keys, config, backups, logs, the program), on the paired machines too;
  projects, agents and conversations stay.
- `nodehop config get|set`, `install-hooks --apply`.
- SSH servers on a port other than 22: `nodehop deploy user@host:port`.

### Changed

- A resumed Claude Code gets a "carry on" message only if it was working; an
  idle one is reopened without spending a turn.
- Stopping Claude Code is fast (~1 s): Ctrl-C until it quits.
- The sleep handoff has a time budget; past it, the server resumes from its last
  complete copy.
- Transfers are all-or-nothing (`--delay-updates --delete-after`).
- CI: Python 3.9 tested on Linux; macOS jobs run once the repository is public
  (macOS runners never start on a private one); manual re-run button.

### Security

- The primary's key is authorized on the server with `restrict` (no forwarding,
  no terminal, no `~/.ssh/rc`).
- Backups are pruned (`backups_keep`, 5 per project).
- SECURITY.md describes what travels, what never does, and the trade-offs.

### Fixed

- Claude Code started over SSH on macOS could not read the keychain ("Not
  logged in"): agents now run in a tmux server started in the graphical session.
- "Do you trust this folder?" blocked resumed agents: trust is carried over.
- Concurrent NodeHop processes could overwrite each other's state.
- Remote arguments starting with `=` were expanded by zsh.
- On Linux, stopping a command waited its whole grace period (the Ctrl-C also
  ends the wrapping shell); it now returns as soon as the job is gone.
- Deploying a second server no longer changes where work goes when the lid
  closes.
- `nodehop doctor` reports a Claude Code that was signed in (`claude auth
  login`) but never opened: its welcome screens would block a resumed agent.

### Documentation

- README: a "Before you start" section listing the only things to prepare on
  both machines (agent installed and signed in, SSH on the always-on machine,
  Tailscale); same list in AGENT_SETUP.md.
- FAQ: closing the lid on battery works as on power.

## 0.1.0

- First version: hand off Claude Code sessions from a MacBook to a Mac mini when
  the lid closes, and back.

[Unreleased]: https://github.com/BuildRunnerFr/NodeHop/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/BuildRunnerFr/NodeHop/releases/tag/v0.2.1
[0.2.0]: https://github.com/BuildRunnerFr/NodeHop/releases/tag/v0.2.0
