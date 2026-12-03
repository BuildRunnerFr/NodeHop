import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nodehop import cli, hooks
from nodehop.config import Config, Peer, Project
from nodehop.core import NodeHop
from nodehop.modules.claude_code import encode_project_path, find_project_dir, latest_session
from nodehop.runner import Runner
from nodehop.state import State


class FakeRunner(Runner):
    """Records commands; simulates tmux sessions and peers being up or down."""

    def __init__(self, tmp: Path):
        super().__init__(log_file=tmp / "test.log")
        self.calls = []
        self.sessions = set()
        self.peer_up = True
        self.fail_rsync = False
        self.sleep = lambda s: None

    def log(self, message):
        pass

    def run(self, argv, check=True, timeout=None, mutating=True):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        rc = 0
        if argv[:2] == ["tmux", "has-session"]:
            rc = 0 if argv[3].lstrip("=") in self.sessions else 1
        elif argv[:2] == ["tmux", "new-session"]:
            self.sessions.add(argv[argv.index("-s") + 1])
        elif argv[:2] == ["tmux", "kill-session"]:
            self.sessions.discard(argv[3].lstrip("="))
        elif argv[0] == "ssh" and " ping" in argv[-1]:
            rc = 0 if self.peer_up else 255
        elif argv[0] == "rsync" and self.fail_rsync:
            rc = 23
        result = subprocess.CompletedProcess(argv, rc, "", "")
        if check and rc != 0:
            from nodehop.runner import CommandError

            raise CommandError(argv, result)
        return result

    def find(self, prefix):
        return [c for c in self.calls if c[: len(prefix)] == prefix]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(
            os.environ, {"NODEHOP_HOME": str(self.tmp / "nh"), "CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.proj = self.tmp / "code" / "my.app"
        self.proj.mkdir(parents=True)
        self.cfg = Config(
            machine="macbook",
            primary="macbook",
            peers={"macmini": Peer(name="macmini", host="mac-mini")},
            projects={"app": Project(name="app", path=str(self.proj))},
            default_target="macmini",
            confirm_polls=2,
        )
        self.runner = FakeRunner(self.tmp)
        self.claude_dir = self.tmp / "claude" / "projects" / encode_project_path(str(self.proj))
        self.claude_dir.mkdir(parents=True)
        (self.claude_dir / "old-session.jsonl").write_text('{"cwd": "%s"}\n' % self.proj)
        newer = self.claude_dir / "abc-123.jsonl"
        newer.write_text('{"cwd": "%s"}\n' % self.proj)
        os.utime(newer, (time.time() + 10, time.time() + 10))

    def hop(self, machine="macbook"):
        self.cfg.machine = machine
        return NodeHop(self.cfg, self.runner, State(self.tmp / f"state-{machine}.json"))


class ClaudeSessionTests(Base):
    def test_encode(self):
        self.assertEqual(encode_project_path("/Users/me/my.app"), "-Users-me-my-app")

    def test_find_direct_and_latest(self):
        found = find_project_dir(str(self.proj))
        self.assertEqual(found, self.claude_dir)
        self.assertEqual(latest_session(found), "abc-123")

    def test_find_by_scanning_cwd(self):
        other = self.tmp / "claude" / "projects" / "renamed-folder"
        self.claude_dir.rename(other)
        self.assertEqual(find_project_dir(str(self.proj)), other)

    def test_missing(self):
        self.assertIsNone(find_project_dir("/nowhere/at/all"))
        self.assertIsNone(latest_session(None))


class HandoffTests(Base):
    def test_handoff_stops_copies_and_resumes_remotely(self):
        self.runner.sessions.add("nh-app")
        done = self.hop().handoff(["app"], "macmini", reason="sleep")
        self.assertEqual(done, ["app"])
        self.assertNotIn("nh-app", self.runner.sessions)  # stopped locally
        rsyncs = self.runner.find(["rsync"])
        self.assertEqual(len(rsyncs), 2)  # project + claude session dir
        self.assertIn("--delete", rsyncs[0])
        self.assertIn("--exclude=node_modules", rsyncs[0])
        self.assertEqual(rsyncs[0][-1], f"mac-mini:{self.proj}/")
        self.assertNotIn("--delete", rsyncs[1])
        receive = [c for c in self.runner.find(["ssh"]) if "receive" in c[-1]]
        self.assertEqual(len(receive), 1)
        self.assertIn('"session_id": "abc-123"', receive[0][-1])
        self.assertIn('"was_running": true', receive[0][-1])
        state = State(self.tmp / "state-macbook.json").get("app")
        self.assertEqual(state["owner"], "macmini")
        self.assertEqual(state["origin"], "macbook")

    def test_failed_transfer_keeps_ownership_and_restarts(self):
        self.runner.sessions.add("nh-app")
        self.runner.fail_rsync = True
        done = self.hop().handoff(["app"], "macmini", reason="manual")
        self.assertEqual(done, [])
        self.assertIn("nh-app", self.runner.sessions)  # restarted here
        self.assertEqual(self.hop().owner("app"), "macbook")

    def test_not_owned_is_skipped(self):
        hop = self.hop()
        hop.state.update("app", owner="macmini")
        self.assertEqual(hop.handoff(["app"], "macmini"), [])
        self.assertEqual(self.runner.find(["rsync"]), [])

    def test_receive_resumes_session_in_tmux(self):
        self.cfg.peers["macbook"] = Peer(name="macbook", host="macbook-pro")
        hop = self.hop("macmini")
        hop.receive("app", "macbook", {"session_id": "abc-123", "was_running": True})
        new = self.runner.find(["tmux", "new-session"])[0]
        self.assertEqual(new[new.index("-c") + 1], str(self.proj))
        self.assertEqual(new[-4:-1], ["claude", "--resume", "abc-123"])
        self.assertEqual(hop.owner("app"), "macmini")

    def test_receive_idle_project_does_not_start(self):
        self.hop("macmini").receive("app", "macbook", {"session_id": None, "was_running": False})
        self.assertEqual(self.runner.find(["tmux", "new-session"]), [])


class WatchTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg.peers = {"macbook": Peer(name="macbook", host="macbook-pro")}
        self.cfg.default_target = None
        self.hop_mini = self.hop("macmini")
        self.hop_mini.state.update("app", owner="macmini", origin="macbook")

    def test_hands_back_after_confirmed_polls(self):
        streaks = {}
        self.assertEqual(self.hop_mini.watch_tick(streaks), [])  # 1st sighting
        self.assertEqual(self.hop_mini.watch_tick(streaks), ["app"])  # confirmed
        self.assertEqual(self.hop_mini.owner("app"), "macbook")

    def test_waits_while_origin_asleep(self):
        self.runner.peer_up = False
        streaks = {}
        for _ in range(3):
            self.assertEqual(self.hop_mini.watch_tick(streaks), [])
        self.assertEqual(self.runner.find(["rsync"]), [])

    def test_flapping_resets_streak(self):
        streaks = {}
        self.hop_mini.watch_tick(streaks)
        self.runner.peer_up = False
        self.hop_mini.watch_tick(streaks)
        self.runner.peer_up = True
        self.assertEqual(self.hop_mini.watch_tick(streaks), [])


class SleepTests(Base):
    def test_on_sleep_only_on_primary(self):
        self.assertEqual(self.hop().on_sleep(), ["app"])
        self.runner.calls.clear()
        self.cfg.primary = "macbook"
        self.cfg.peers["macbook"] = Peer(name="macbook", host="x")
        self.assertEqual(self.hop("macmini").on_sleep(), [])


class HooksTests(unittest.TestCase):
    def test_upsert_block_is_idempotent_and_keeps_user_lines(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / ".sleep"
            f.write_text("#!/bin/sh\necho mine\n")
            hooks.upsert_block(f, "nodehop on-sleep")
            hooks.upsert_block(f, "nodehop on-sleep --v2")
            text = f.read_text()
            self.assertIn("echo mine", text)
            self.assertEqual(text.count(hooks.BEGIN), 1)
            self.assertIn("--v2", text)
            self.assertTrue(os.access(f, os.X_OK))


class CliTests(unittest.TestCase):
    def test_init_peer_project_roundtrip(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_HOME": d}):
            proj = Path(d) / "work" / "proj"
            proj.mkdir(parents=True)
            self.assertEqual(cli.main(["init", "--name", "macbook"]), 0)
            self.assertEqual(cli.main(["peer", "add", "macmini", "--host", "mac-mini", "--default"]), 0)
            self.assertEqual(cli.main(["project", "add", str(proj)]), 0)
            cfg = Config.load()
            self.assertEqual(cfg.primary, "macbook")
            self.assertEqual(cfg.target(), "macmini")
            self.assertEqual(cfg.project("proj").path, str(proj.resolve()))
            raw = json.loads(Config.path().read_text())
            self.assertNotIn("name", raw["peers"]["macmini"])

    def test_refuses_home_as_project(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_HOME": d}):
            cli.main(["init", "--name", "macbook"])
            self.assertEqual(cli.main(["project", "add", str(Path.home())]), 1)


if __name__ == "__main__":
    unittest.main()
