# Contributing to NodeHop

Thanks for helping! NodeHop is small on purpose: a few Python modules, no
dependencies, and a test suite that runs anywhere in about a second.

## Setup

```sh
git clone https://github.com/BuildRunnerFr/NodeHop && cd NodeHop
pipx install --editable .        # or: python3 -m pip install -e .
python3 -m unittest discover -s tests -v
```

## Ground rules

- **Standard library only**, compatible with Python 3.9.
- **Every system command goes through `Runner.run`** (so dry-run, logging and the
  `FakeRunner` tests keep working); state changes go through `NodeHop._record`.
- **Tests need no network, tmux, SSH or desktop.** Use the `FakeRunner` in
  `tests/test_nodehop.py`; the desktop module is mocked.
- **Never handle passwords.** NodeHop uses its own SSH key; anything that needs
  a password or `sudo` is left to the person, with the exact command.
- **Transfers must stay all-or-nothing**: a cut transfer must not damage the
  copy on the other side.
- User-facing text is in English; anything an agent may read gets `--json`.

[CLAUDE.md](CLAUDE.md) explains the design, the flows and the lessons learned;
read it before changing the relay.

## Pull requests

- One topic per pull request, with tests.
- Run the test suite; CI runs it on macOS and Linux (Python 3.10 and 3.13) and with macOS's own Python 3.9.
- Describe how you checked it on real machines when it touches sleep, SSH,
  tmux or the agent itself: those paths cannot be fully faked.
- Do not commit personal context (host names, user names, keys, logs): keep it
  in `CLAUDE.local.md`, which git ignores.

## Adding an agent

Each agent is a `Module` subclass in `nodehop/modules/` (see `claude_code.py`
and `codex.py`): where its sessions live and which ones belong to a project
(`snapshot`, `payload`), how to put them in place on the other machine with the
paths rewritten (`accept_payload`), how to resume one (`command`), and how to
tell from its terminal that it is working (`is_busy`). Register it in
`nodehop/modules/__init__.py` (and in `AGENTS` for `nodehop on --agent`), add
`FakeRunner` tests, and check a real round trip between two machines.

## Ideas welcome

- More agents (Gemini CLI, Aider, …), a notebook, a simulation.
- Sending the newest checkpoint first, and lighter checkpoints on slow links.
- More than two machines.
