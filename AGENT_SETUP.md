# Installing NodeHop — instructions for an AI agent

You were asked to install NodeHop on the person's machines. The usual setup:
the **primary** is the Mac the person works on (a laptop), the **server** is an
always-on Mac (e.g. a Mac mini) or a Linux server, often without a screen. You are **not**
developing NodeHop (ignore CLAUDE.md, it is for contributors). Follow these
steps; each is safe to re-run.

**One agent, on one machine, is enough** — preferably on the primary (the
laptop). NodeHop installs itself on the other machine over SSH. Nobody needs to
start an agent over there.

## Ground rules

- Talk to the person in their language. Ask the questions NodeHop gives you;
  use your question tool if you have one, with the `choices` it lists and the
  `default` preselected.
- The `unattended` step is the person's decision, not yours: always put both of
  its questions to them (permission mode, and Remote Control, which is off
  unless they say yes). Never answer them yourself.
- Never type, ask for, or store a password. The only password ever needed is
  typed by the person into `ssh-copy-id`, in their own terminal.
- Anything starting with `sudo`, and turning on Remote Login / an SSH server,
  belongs to the person: give them the exact command or setting, then continue
  once they confirm.
- Never resolve a conflict between two agents for the person
  (`nodehop resolve --keep …`): they choose.

## 1. Prerequisites on this machine

Python 3.9+, `ssh`, `rsync`, `tmux`, and the person's agent: Claude Code
and/or Codex, signed in.

What the person prepares themselves, on **both machines**, before you start
(check it with them; do the rest yourself):

- Claude Code (or Codex) installed, signed in with their account, and opened
  once. NodeHop never moves a login between machines.
- On the always-on machine, an SSH server (Remote Login on macOS,
  `openssh-server` on Linux).
- Tailscale, recommended, signed in to the same account on both.

```sh
# macOS
command -v brew || echo "Homebrew missing: ask the person to install it (https://brew.sh)"
brew list tmux >/dev/null 2>&1 || brew install tmux
brew list pipx >/dev/null 2>&1 || brew install pipx
# Linux (usually the server; Debian/Ubuntu shown, dnf/pacman elsewhere) — needs sudo, so ask the person
sudo apt install -y tmux rsync pipx openssh-client
# both
command -v claude || command -v codex || echo "No agent: ask the person to install Claude Code or Codex and sign in"
```

## 2. Install NodeHop here

```sh
git clone https://github.com/BuildRunnerFr/NodeHop ~/.local/share/nodehop-src 2>/dev/null \
  || git -C ~/.local/share/nodehop-src pull --ff-only
pipx install --force ~/.local/share/nodehop-src
nodehop --version
```

## 3. Let NodeHop drive: the onboarding loop

```sh
nodehop onboard --json
```

It answers with what is done and the **next step**:

```json
{
  "complete": false,
  "steps": [{"id": "machine", "title": "Set up this machine", "status": "todo"}, …],
  "next": {
    "id": "machine",
    "why": "NodeHop needs a name and a role for this machine.",
    "questions": [
      {"id": "role", "ask": "Is this the main machine …?", "default": "primary",
       "choices": [{"value": "primary", "label": "Primary: the laptop I work on"}, …]},
      {"id": "name", "ask": "Short name for this machine?", "default": "macbook-pro"}
    ],
    "command": "nodehop setup --name {name} {role_flag} --json",
    "fill": {"role_flag": {"role=primary": "--primary", "role=server": ""}}
  }
}
```

Repeat until `complete` is true:

1. Ask the person each question of `next.questions` (skip one whose `when`
   does not match an earlier answer; `optional` ones may stay empty).
2. Build the command: replace each `{id}` in `next.command` with the answer,
   shell-quoted. Entries of `fill` pick a text from an answer
   (`"role=primary": "--primary"`); `defaults_from` gives an empty answer the
   short form of another (`other_name` ← `host`). If `skip_if` matches an
   answer, do not run anything and call `nodehop onboard --json --skip <id>`
   from then on.
3. Run it and read its JSON. Follow `then` and `if_it_fails` when present.
4. Call `nodehop onboard --json` again.

What the steps do, so you can explain them:

| step | what happens |
| --- | --- |
| `machine` | config, NodeHop's own SSH key (`~/.ssh/nodehop_ed25519`), first checks |
| `pair` | `nodehop deploy`: installs NodeHop on the other machine over SSH, sets it up with the opposite role, pairs both, and installs its background job (the fallback watcher) |
| `hooks` | this machine's background jobs (primary: sleep/wake hooks with SleepWatcher on macOS, pre-sync every 30 s) |
| `projects` | `nodehop on <folder>`: which project to protect (Claude Code, or a long command such as a training script) |
| `unattended` | how a resumed agent handles permission prompts with nobody there (`auto`, `acceptEdits` or `default`), and whether its sessions show in the Claude app (Remote Control, off unless the person says yes) |
| `check` | `nodehop doctor`: relay every `fail` with its `fix`; this is where onboarding ends |

### When `pair` fails

- **"cannot open an SSH session … without a password yet"**: first contact.
  Give the person the `ssh-copy-id …` command from the error, to run in their
  own terminal (they type the other machine's password once). Then retry.
- **SSH server off over there** (connection refused / timed out): the other
  machine needs an SSH server. macOS: System Settings > General > Sharing >
  Remote Login (headless Mac: `sudo systemsetup -setremotelogin on` over
  Screen Sharing). Linux: `sudo apt install -y openssh-server && sudo systemctl
  enable --now ssh`, or with Tailscale `sudo tailscale up --ssh`.
- On the other machine, the same agent must be installed and signed in. Codex:
  `codex login`. Claude Code: logged in **and opened once** (`claude`, then its first questions: theme, sign-in…; `claude auth
  login` alone is not enough, a resumed agent would wait on the welcome
  screens), and tmux installed: `remote_checks` in the report says if not.
  On a headless Linux server the person does it over SSH.

The primary itself never needs an SSH server: it only makes outgoing
connections.

## 4. Tell the person

- Both machines' names and roles, and what `nodehop doctor` says.
- What is left for them (anything with sudo, Remote Login, Claude Code login).
- How to use it: `nodehop on` in a project folder, `nodehop start <project>`,
  `nodehop attach <project>`, `nodehop status`. Closing the lid hands the work
  off, opening it brings it back; if two agents ever worked in parallel, a
  window asks which one to keep.

## Without an agent

The person can run `nodehop onboard` in a terminal: the same steps, with
arrow-key menus.

## Fallback: one agent per machine

If the primary cannot reach the other machine over SSH at all, pair with
tokens: `nodehop setup --name <name> [--primary] --json` prints a `token` on
each machine; run `nodehop pair '<token of the other machine>' --json` on each
side (the person carries the tokens between the two agents).
