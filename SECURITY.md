# Security

NodeHop moves your work between **your own machines**. It is built so that the
laptop accepts no connection at all, the always-on machine accepts only the
laptop, and no password or agent credential ever travels.

## What NodeHop can reach

- **Its own SSH key** (`~/.ssh/nodehop_ed25519`, without passphrase so it works
  at sleep time with nobody there), used only to reach the machines you paired.
- **Only the server authorizes a key**: the primary's, in
  `~/.ssh/authorized_keys`, tagged `nodehop-peer:<name>` and marked `restrict`
  (no port, agent or X11 forwarding, no terminal, no `~/.ssh/rc`). The primary
  (your laptop) authorizes nobody and needs no SSH server.
- **First contact** accepts the server's host key once
  (`StrictHostKeyChecking=accept-new`); a changed host key afterwards is refused.
  Pair over a network you trust (home, Tailscale).
- **Pairing tokens** hold a machine name, a user name, host names and a
  **public** key. Nothing secret.
- **No passwords**: NodeHop never asks for, types or stores one. The only one is
  typed by you into `ssh-copy-id`, once.
- **No agent credentials travel**: Claude Code and Codex stay signed in on each
  machine with their own login. NodeHop copies a project's conversation files,
  never `~/.claude/.credentials.json`, the keychain, or `~/.codex/auth.json`.
  For Codex it sends only the conversations of the project being moved.
- **Encrypted in transit**: everything goes through SSH (and Tailscale, if used).
- **No telemetry**, no third-party service. The only network traffic is SSH
  between your machines.

## What you should know

- **Both machines see the same data.** The project folder is copied as is,
  including uncommitted work and files such as `.env`; conversations go with it.
  Only pair machines you trust equally. Add paths you never want copied to
  `excludes` (`nodehop config set excludes '[…]'`).
- **Anyone who can use your account on the laptop can log in to the server** as
  you, with NodeHop's key (limited by `restrict`, but a shell command still
  runs). Protect the laptop's account as you protect the server.
- **Unattended agents act on their own.** With `unattended` set to `auto`, a
  resumed Claude Code lets its auto mode decide permission prompts (it has its
  own safeguards); Codex runs without approvals but sandboxed to the project
  folder. Choose `acceptEdits` or `default` if you prefer that nothing outside
  file edits happens without you.
- **Remote Control** (`remote_control`, off by default) makes NodeHop's Claude
  Code sessions visible and controllable from your Claude account (app, web).
  Anyone signed in to that account can see and drive them.
- **Backups** (`~/.config/nodehop/backups/`) hold full copies of a project after
  a fallback or a conflict; only the last `backups_keep` (5) per project are kept.
- **Training checkpoints** are loaded with `torch.load` / `pickle`, which runs
  code stored in the file: only resume from checkpoints your own jobs wrote.
- **Agents' internal files** (session formats, `~/.claude.json`,
  `~/.codex/config.toml`) are read and, for folder trust, written by NodeHop;
  folder trust is only carried over when you had already trusted the folder on
  the other machine.

## Undo

- `nodehop peer remove <name>` removes the peer and its key from
  `authorized_keys`.
- Delete `~/.ssh/nodehop_ed25519*` to retire NodeHop's key.
- `nodehop off <project>` stops covering a project; nothing is deleted.

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's
[private vulnerability reporting](https://github.com/BuildRunnerFr/NodeHop/security/advisories/new)
for this repository.
