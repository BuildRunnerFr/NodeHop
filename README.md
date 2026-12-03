# NodeHop

**Close your laptop. Your agents keep working.**

NodeHop hands off running agent work between your machines. Close the lid of your
MacBook and the Claude Code session you were running is stopped, copied to your
always-on Mac mini, and resumed there, conversation included. Open the lid again
and NodeHop hands it back.

Think of it as a relay race: the fast runner (your laptop) passes the baton to a
second runner (your desktop or home server), who keeps going at its own pace
until the first one is back.

```
 MacBook (primary)                         Mac mini (always on)
 ─────────────────                         ────────────────────
 lid closes ──► nodehop on-sleep
                 1. stop agent (tmux)
                 2. rsync project + session ──────► files land at the same path
                 3. ssh: nodehop receive ─────────► claude --resume <session>
                                                     (in tmux session nh-<project>)
 lid opens                                 nodehop watch sees the MacBook is back
            ◄───────────────────────────── hands the project back the same way
```

## Status

Early (v0.1). Works with **Claude Code** on **macOS**. Zero dependencies beyond
Python 3.9+, `ssh`, `rsync` and `tmux`.

Planned modules: PyTorch training (resume from the last checkpoint), generic
commands.

## How it works

- Every machine runs the same tool with its own small config. One machine is the
  **primary** (the one you actually sit at); the others receive work when it
  sleeps.
- Agents run inside a tmux session named `nh-<project>`, so NodeHop can stop them
  cleanly before a handoff and you can attach to them from anywhere.
- A handoff = stop the agent → rsync the project folder (uncommitted changes
  included) and Claude Code's session file → run `nodehop receive` on the other
  machine, which resumes the same conversation with `claude --resume`.
- The other machine runs `nodehop watch`: it polls the origin machine and, once
  it has answered several polls in a row, hands the work back.
- Ownership is tracked per project, and a lock prevents a sleep handoff and a
  handback from overlapping.

## Requirements

- Projects at the **same absolute path** on every machine (same user name is
  the easiest way). Claude Code ties sessions to the project path.
- Passwordless SSH between the machines. [Tailscale](https://tailscale.com) with
  Tailscale SSH works well, and works away from home too.
- `tmux` and Claude Code installed and logged in on every machine.
- On the primary: [SleepWatcher](https://www.bernhard-baehr.de/) (`brew install sleepwatcher`).

## Install

```sh
pipx install git+https://github.com/BuildRunnerFr/NodeHop
# or, from a clone:
pipx install .
```

## Set up

On the MacBook (primary):

```sh
nodehop init --name macbook
nodehop peer add macmini --host mac-mini --default   # Tailscale or SSH host name
nodehop project add ~/code/my-app
nodehop install-hooks        # then run the commands it prints
```

On the Mac mini:

```sh
nodehop init --name macmini --primary macbook
nodehop peer add macbook --host macbook-pro
nodehop project add ~/code/my-app
nodehop install-hooks        # installs the `watch` background agent
```

## Use

```sh
nodehop start my-app          # start Claude Code in tmux (use --resume to continue the last session)
nodehop attach my-app         # open its terminal; detach with Ctrl-b d
nodehop status                # who owns what
nodehop handoff --to macmini  # hand off now, without closing the lid
nodehop pull my-app           # bring a project back here
nodehop -n handoff            # dry run: print every command, change nothing
```

Config lives in `~/.config/nodehop/config.json`. Useful keys:

| key | default | what it does |
| --- | --- | --- |
| `excludes` | `node_modules`, `.venv`, … | not copied (rebuild them on each machine) |
| `claude_args` | `[]` | extra flags, e.g. `["--permission-mode", "acceptEdits"]` so the resumed agent is not stuck on a permission prompt with nobody there |
| `resume_prompt` | short "carry on" message | first message sent to the resumed session |
| `poll_seconds` / `confirm_polls` | `30` / `2` | how fast work comes back |
| `extra_path` | Homebrew + `~/.local/bin` | PATH used for commands over SSH |

## Caveats

- **Time at sleep is short.** macOS gives the sleep hook little time, so the
  primary pre-syncs every 5 minutes (`nodehop sync`); the final handoff then
  only sends what changed. Run `nodehop handoff` yourself before closing the
  lid if you are about to leave with large changes.
- **Interrupted mid-action.** An agent stopped halfway through a step resumes
  from its conversation, not from the exact instruction it was running. The
  resume prompt asks it to check the project state first.
- **Claude Code internals.** Session files live in
  `~/.claude/projects/<encoded path>/<id>.jsonl`. This is not a public API and
  may change; NodeHop falls back to scanning session files for their working
  directory.
- **`--delete`.** The project folder on the receiving machine is made identical
  to the sender's. Do not edit the same project on both machines at once.

## Development

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT
