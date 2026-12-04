# Security

## What NodeHop can reach

- It creates its own SSH key (`~/.ssh/nodehop_ed25519`, no passphrase, so it can
  work at sleep time with nobody there). It is used only to reach the machines
  you paired.
- Only the always-on machine (the server) authorizes a key: the primary's,
  tagged `nodehop-peer:<name>` in `~/.ssh/authorized_keys`. The primary (your
  laptop) authorizes nobody and needs no SSH server.
- Pairing tokens contain a machine name, a user name, host names and a
  **public** key. Nothing secret.
- NodeHop never asks for, types or stores a password. The only password is the
  one you type yourself into `ssh-copy-id`, once.
- Project folders and Claude Code conversations are copied between your
  machines over SSH. Treat both machines as equally trusted.

To undo a pairing: `nodehop peer remove <name>` (removes the peer and its key
from `authorized_keys`), and delete `~/.ssh/nodehop_ed25519*` if you want.

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's
[private vulnerability reporting](https://github.com/BuildRunnerFr/NodeHop/security/advisories/new)
for this repository. You will get an answer as soon as possible.
