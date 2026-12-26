import base64
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nodehop import cli, deploy, doctor, hooks, pairing
from nodehop.config import Config, ConfigError, Peer, Project
from nodehop.core import NodeHop
from nodehop.modules.claude_code import (
    encode_project_path,
    find_project_dir,
    latest_session,
    rewrite_session_file,
)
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
        self.remote_path = None  # None: the peer keeps the sender's path
        self.remote_inbox = "/remote/nh/inbox/app"
        self.answers = []  # (substring of the remote command, returncode, stdout)
        self.ctrl_c = {}
        self.quits_after = 3  # Claude Code at work: interrupt, then two more Ctrl-C to quit
        self.pane = "❯ \n  ⏵⏵ accept edits on · esc to interrupt"  # an agent at work
        self.sleep = lambda s: None

    def log(self, message):
        pass

    def run(self, argv, check=True, timeout=None, mutating=True, interactive=False):
        argv = [str(a) for a in argv]
        if argv[0] == "systemd-run" and "tmux" in argv:  # Linux: tmux started inside a user scope
            self.calls.append(argv)
            return self.run(argv[argv.index("tmux"):], check=check, timeout=timeout, mutating=mutating)
        if argv[:3] == ["tmux", "-L", "nodehop"]:
            argv = ["tmux", *argv[3:]]  # every test speaks to NodeHop's own tmux server
        self.calls.append(argv)
        rc = 0
        if argv[:2] == ["tmux", "has-session"]:
            rc = 0 if argv[3].lstrip("=") in self.sessions else 1
        elif argv[:2] == ["tmux", "capture-pane"]:
            return subprocess.CompletedProcess(argv, 0, self.pane, "")
        elif argv[:2] == ["tmux", "new-session"]:
            self.sessions.add(argv[argv.index("-s") + 1])
        elif argv[:2] == ["tmux", "send-keys"] and argv[-1] == "C-c":
            name = argv[3].lstrip("=").rstrip(":")
            self.ctrl_c[name] = self.ctrl_c.get(name, 0) + 1
            if self.ctrl_c[name] >= self.quits_after:
                self.sessions.discard(name)  # the agent quit by itself
        elif argv[:2] == ["tmux", "kill-session"]:
            self.sessions.discard(argv[3].lstrip("="))
        elif argv[0] == "ssh" and any(sub in argv[-1] for sub, _, _ in self.answers):
            sub, rc, out = next(x for x in self.answers if x[0] in argv[-1])
            result = subprocess.CompletedProcess(argv, rc, out, "")
            if check and rc != 0:
                from nodehop.runner import CommandError

                raise CommandError(argv, result)
            return result
        elif argv[0] == "ssh" and " ping" in argv[-1]:
            rc = 0 if self.peer_up else 255
        elif argv[0] == "ssh" and " prepare " in argv[-1]:
            words = shlex.split(argv[-1].split("; ", 1)[1])
            origin = words[words.index("--origin-path") + 1]
            out = json.dumps({"path": self.remote_path or origin, "inbox": self.remote_inbox})
            return subprocess.CompletedProcess(argv, 0, out + "\n", "")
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
        # Same behaviour whatever machine runs the tests (macOS laptop, Linux CI with systemd).
        systemd = mock.patch("nodehop.modules.base.has_systemd_run", return_value=False)
        systemd.start()
        self.addCleanup(systemd.stop)
        self.desktop = mock.patch("nodehop.core.gui")  # never open real windows from tests
        self.gui = self.desktop.start()
        self.addCleanup(self.desktop.stop)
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
        self.assertIn("--delete-after", rsyncs[0])  # never before the new files are complete
        self.assertIn("--delay-updates", rsyncs[0])
        self.assertIn("--exclude=node_modules", rsyncs[0])
        self.assertEqual(rsyncs[0][-1], f"mac-mini:{self.proj}/")
        self.assertIn("--delete-after", rsyncs[1])  # inbox is an exact copy
        self.assertEqual(rsyncs[1][-1], "mac-mini:/remote/nh/inbox/app/claude/")
        self.assertIn("StrictHostKeyChecking=accept-new", rsyncs[0][rsyncs[0].index("-e") + 1])
        receive = [c for c in self.runner.find(["ssh"]) if "receive" in c[-1]]
        self.assertEqual(len(receive), 1)
        self.assertIn('"session_id": "abc-123"', receive[0][-1])
        self.assertIn('"was_running": true', receive[0][-1])
        self.assertIn('"was_busy": true', receive[0][-1])
        state = State(self.tmp / "state-macbook.json").get("app")
        self.assertEqual(state["owner"], "macmini")
        self.assertEqual(state["origin"], "macbook")

    def test_idle_agent_is_reopened_without_spending_a_turn(self):
        self.runner.sessions.add("nh-app")
        self.runner.pane = "❯ \n  ⏵⏵ accept edits on (shift+tab to cycle)"
        self.hop().handoff(["app"], "macmini", reason="sleep")
        receive = [c for c in self.runner.find(["ssh"]) if "receive" in c[-1]][0][-1]
        self.assertIn('"was_busy": false', receive)
        self.runner.calls.clear()
        self.hop("macmini").receive("app", "macbook", {"session_id": "abc-123", "was_running": True, "was_busy": False})
        start = self.runner.find(["tmux", "new-session"])[0]
        self.assertEqual(start[-2:], ["--resume", "abc-123"])  # no prompt: the agent just waits

    def test_agent_waiting_on_a_permission_counts_as_busy(self):
        from nodehop.modules.claude_code import ClaudeCodeModule

        self.runner.sessions.add("nh-app")
        self.runner.pane = " Do you want to proceed?\n ❯ 1. Yes\n Esc to cancel · Tab to amend"
        self.assertTrue(ClaudeCodeModule(self.cfg, self.runner).is_busy(self.cfg.project("app")))

    def test_stop_sends_ctrl_c_until_the_agent_quits(self):
        self.runner.sessions.add("nh-app")
        self.assertTrue(self.hop().stop("app"))
        self.assertEqual(self.runner.ctrl_c["nh-app"], 3)
        self.assertEqual(self.runner.find(["tmux", "kill-session"]), [])  # quit cleanly, no kill

    def test_stop_kills_an_agent_that_does_not_quit(self):
        self.runner.sessions.add("nh-app")
        self.runner.quits_after = 99
        self.assertTrue(self.hop().stop("app"))
        self.assertEqual(self.runner.ctrl_c["nh-app"], 6)
        self.assertEqual(len(self.runner.find(["tmux", "kill-session"])), 1)
        self.assertNotIn("nh-app", self.runner.sessions)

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


class FailoverTests(Base):
    """The primary vanishes without going to sleep (battery, crash, lost network)."""

    def setUp(self):
        super().setUp()
        self.mini = self.hop("macmini")  # cfg.primary stays "macbook"
        self.cfg.peers = {"macbook": Peer(name="macbook", host="macbook-pro")}
        self.busy = {"path": str(self.proj), "session_id": "abc-123", "was_running": True, "was_busy": True, "copied": True}

    def test_heartbeat_records_presence_and_what_was_in_progress(self):
        self.mini.heartbeat("macbook", {"app": self.busy})
        self.assertIn("last_seen", self.mini.state.peer("macbook"))
        self.assertTrue(self.mini.state.get("app")["presync"]["was_busy"])

    def test_takes_over_busy_work_only_after_the_silence_limit(self):
        self.mini.heartbeat("macbook", {"app": self.busy})
        seen = self.mini.state.peer("macbook")["last_seen"]
        self.assertEqual(self.mini.failover_tick(now=seen + 90), [])
        self.assertEqual(self.mini.failover_tick(now=seen + 130), ["app"])
        self.assertEqual(self.mini.owner("app"), "macmini")
        self.assertEqual(self.mini.state.get("app")["reason"], "failover")
        start = self.runner.find(["tmux", "new-session"])[0]
        self.assertIn("NodeHop fallback", start[-1])
        self.assertEqual(self.mini.failover_tick(now=seen + 20 * 60), [])  # only once

    def test_idle_work_and_work_handed_off_at_sleep_are_left_alone(self):
        self.mini.heartbeat("macbook", {"app": dict(self.busy, was_busy=False)})
        seen = self.mini.state.peer("macbook")["last_seen"]
        self.assertEqual(self.mini.failover_tick(now=seen + 3600), [])
        self.mini.heartbeat("macbook", {"app": self.busy})
        self.mini.state.update("app", owner="macmini", reason="received")  # came at sleep, as planned
        self.assertEqual(self.mini.failover_tick(now=time.time() + 3600), [])

    def test_switching_a_project_off_stops_covering_it(self):
        self.mini.heartbeat("macbook", {"app": self.busy})
        self.mini.heartbeat("macbook", {})  # `nodehop off app` on the primary
        self.assertIsNone(self.mini.state.get("app")["presync"])
        self.assertEqual(self.mini.failover_tick(now=time.time() + 3600), [])

    def test_light_heartbeat_keeps_the_copy_but_updates_busy(self):
        self.mini.heartbeat("macbook", {"app": self.busy})
        self.mini.heartbeat("macbook", {"app": {"was_busy": False, "copied": False}})
        presync = self.mini.state.get("app")["presync"]
        self.assertEqual(presync["session_id"], "abc-123")
        self.assertFalse(presync["was_busy"])

    def test_fallback_can_be_turned_off(self):
        self.cfg.failover_minutes = 0
        self.mini.heartbeat("macbook", {"app": self.busy})
        self.assertEqual(self.mini.failover_tick(now=time.time() + 86400), [])

    def test_sync_copies_every_five_minutes_but_beats_every_time(self):
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mac-mini")}
        hop = self.hop()
        hop.sync("macmini")
        hop.sync("macmini")  # 30 s later: heartbeat only
        self.assertEqual(len(self.runner.find(["rsync"])), 2)  # project + session, once
        beats = [c[-1] for c in self.runner.find(["ssh"]) if " heartbeat " in c[-1]]
        self.assertEqual(len(beats), 2)
        self.assertIn('"copied": false', beats[1])
        hop.state.update_local(last_copy=0)
        hop.sync("macmini")
        self.assertEqual(len(self.runner.find(["rsync"])), 4)

    def test_heartbeats_keep_going_during_a_long_copy(self):
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mac-mini")}
        self.cfg.beat_seconds = 0.05
        real_run = self.runner.run

        def slow_rsync(argv, **kw):
            if argv[0] == "rsync":
                time.sleep(0.3)
            return real_run(argv, **kw)

        self.runner.run = slow_rsync
        self.hop().sync("macmini")
        beats = [c for c in self.runner.find(["ssh"]) if " heartbeat " in c[-1]]
        self.assertGreaterEqual(len(beats), 3)  # during the copy, plus the final one

    def test_inactive_projects_are_left_alone(self):
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mac-mini")}
        self.cfg.projects["app"].active = False
        hop = self.hop()
        hop.sync("macmini")
        self.assertEqual(self.runner.find(["rsync"]), [])
        self.assertIn('--meta \'{}\'', [c[-1] for c in self.runner.find(["ssh"]) if " heartbeat " in c[-1]][0])
        self.assertEqual(hop.on_sleep(), [])

    def test_sync_sends_heartbeat_after_the_copies(self):
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mac-mini")}
        self.runner.sessions.add("nh-app")
        self.hop().sync("macmini")
        ssh = [c[-1] for c in self.runner.find(["ssh"])]
        beat = [i for i, c in enumerate(ssh) if " heartbeat " in c]
        self.assertEqual(len(beat), 1)
        self.assertIn('"was_busy": true', ssh[beat[0]])
        rsync_after = [c for c in self.runner.calls[self.runner.calls.index(self.runner.find(["ssh"])[-1]):] if c[0] == "rsync"]
        self.assertEqual(rsync_after, [])  # nothing copied after the heartbeat


class ReconcileTests(Base):
    """The primary is back: who wins?"""

    def setUp(self):
        super().setUp()
        self.claim = (" claims ", 0, json.dumps({"app": {"owner": "macmini", "reason": "failover"}}) + "\n")
        self.runner.answers.append(self.claim)

    def test_two_live_agents_pause_the_server_and_ask(self):
        self.runner.sessions.add("nh-app")
        hop = self.hop()
        self.assertEqual(hop.reconcile("macmini"), [])
        ssh = [c[-1] for c in self.runner.find(["ssh"])]
        self.assertTrue(any(" pause app" in c for c in ssh))
        self.assertFalse(any(" abandon " in c for c in ssh))  # nothing decided yet
        self.assertTrue(hop.in_conflict("app"))
        self.assertIn("nh-app", self.runner.sessions)  # the agent here keeps going
        self.assertTrue(self.gui.ask_conflict.called or self.gui.notify.called)  # the person is told
        self.assertNotIn("app", hop.active_here())  # no pushes over the other version meanwhile
        hop.reconcile("macmini")  # asked again: still one pause only
        self.assertEqual(sum(" pause app" in c[-1] for c in self.runner.find(["ssh"])), 1)

    def conflicted(self):
        self.runner.sessions.add("nh-app")
        hop = self.hop()
        hop.reconcile("macmini")
        other = {"running": False, "busy": False, "actions": 12, "last_activity": time.time() - 30,
                 "last_message": "Wrote 89.", "files": ["compteur5.txt"], "files_count": 1}
        self.runner.answers.append((" progress app ", 0, json.dumps(other) + "\n"))
        return hop

    def test_window_gets_the_report_of_both_sides(self):
        hop = self.conflicted()
        self.gui.reset_mock()
        hop.ask_person("app")
        report = self.gui.ask_conflict.call_args[0][0]
        self.assertEqual((report["here"]["machine"], report["there"]["machine"]), ("macbook", "macmini"))

    def test_dialog_text_is_precise(self):
        from nodehop import gui as real_gui

        hop = self.conflicted()
        text = real_gui.dialog_text(hop.conflict_report("app"))
        self.assertIn("MACMINI", text)
        self.assertIn("12 actions (commands, file edits)", text)
        self.assertIn("Files changed: compteur5.txt", text)
        self.assertIn("nothing is deleted", text)
        self.assertEqual([k for k, _ in real_gui.choices(hop.conflict_report("app"))], ["here", "there", "merge"])

    def test_report_shows_both_sides(self):
        hop = self.conflicted()
        report = hop.conflict_report("app")
        self.assertEqual(report["there"]["machine"], "macmini")
        self.assertEqual(report["there"]["actions"], 12)
        self.assertEqual(report["here"]["machine"], "macbook")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.show_conflict(report)
        self.assertIn("Two agents worked in parallel on app", out.getvalue())
        self.assertIn("Wrote 89.", out.getvalue())
        self.assertIn("Work done", out.getvalue())

    def test_keep_here(self):
        hop = self.conflicted()
        hop.resolve("app", "here")
        self.assertTrue(any(" abandon app --to macbook" in c[-1] for c in self.runner.find(["ssh"])))
        self.assertFalse(hop.in_conflict("app"))
        self.assertIn("app", hop.active_here())

    def test_keep_there(self):
        hop = self.conflicted()
        meta = {"path": str(self.proj), "session_id": "abc-123", "was_running": False, "was_busy": False}
        self.runner.answers.insert(0, (" release app ", 0, json.dumps(meta) + "\n"))
        hop.resolve("app", "there")
        self.assertEqual(hop.owner("app"), "macbook")  # pulled back
        self.assertTrue(list((self.tmp / "nh" / "backups").glob("app-*")))
        self.assertIn("nh-app", self.runner.sessions)  # restarted from the kept version
        self.assertFalse(hop.in_conflict("app"))

    def test_merge_briefs_the_agent_here(self):
        hop = self.conflicted()
        meta = {"path": "/Users/alice/code/my.app", "session_id": "abc-123",
                "claude_dir": "/Users/alice/.claude/projects/x", "was_running": False}
        self.runner.answers.insert(0, (" release app ", 0, json.dumps(meta) + "\n"))
        result = hop.resolve("app", "merge")
        self.assertTrue(result["briefed"])
        typed = [c for c in self.runner.find(["tmux", "send-keys"]) if "-l" in c][-1][-1]
        self.assertIn("another copy of you kept working", typed)
        self.assertIn(result["other_version"], typed)
        pulls = [c for c in self.runner.find(["rsync"]) if c[-2].startswith("mac-mini:")]
        self.assertTrue(pulls[0][-1].startswith(result["other_version"]))

    def test_crashed_primary_backs_up_then_takes_the_server_version(self):
        (self.proj / "mine.txt").write_text("written after the last sync")
        meta = {"path": str(self.proj), "session_id": "abc-123", "was_running": True, "was_busy": True}
        self.runner.answers.append((" release app ", 0, json.dumps(meta) + "\n"))
        self.assertEqual(self.hop().reconcile("macmini"), ["app"])
        backups = list((self.tmp / "nh" / "backups").glob("app-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "project" / "mine.txt").read_text(), "written after the last sync")
        self.assertTrue((backups[0] / "claude" / "abc-123.jsonl").exists())
        self.assertEqual(self.hop().owner("app"), "macbook")  # pulled back
        self.assertTrue(self.runner.find(["rsync"]))

    def test_backups_do_not_pile_up(self):
        hop = self.hop()
        self.cfg.backups_keep = 2
        made = []
        for i in range(4):
            dest = hop.backup("app", f"round {i}")
            os.utime(dest, (time.time() + i, time.time() + i))
            made.append(dest)
        left = sorted(p.name for p in (self.tmp / "nh" / "backups").glob("app-*"))
        self.assertEqual(left, sorted(p.name for p in made[-2:]))

    def test_versions_fetched_for_a_merge_do_not_pile_up(self):
        hop = self.conflicted()
        self.cfg.backups_keep = 2
        made = [hop.backup("app", "oldest"), hop.backup("app", "old")]
        for i, dest in enumerate(made):
            os.utime(dest, (time.time() - 100 + i, time.time() - 100 + i))
        meta = {"path": "/Users/alice/code/my.app", "session_id": "abc-123",
                "claude_dir": "/Users/alice/.claude/projects/x", "was_running": False}
        self.runner.answers.insert(0, (" release app ", 0, json.dumps(meta) + "\n"))
        with mock.patch("nodehop.transport.SSHTransport.pull_dir",
                        side_effect=lambda remote, local, **options: local.mkdir(parents=True)):
            other = Path(hop.resolve("app", "merge")["other_version"])
        self.assertEqual(set((self.tmp / "nh" / "backups").iterdir()), {made[1], other})
        self.assertIn("macmini", (other / "WHY.txt").read_text())
        for i in (1, 2):  # and it makes room in turn
            dest = hop.backup("app", "newer")
            os.utime(dest, (time.time() + i, time.time() + i))
        self.assertFalse(other.exists())

    def test_remote_control_and_auto_mode(self):
        from nodehop.modules.claude_code import ClaudeCodeModule

        self.cfg.remote_control = True
        self.cfg.claude_args = ["--permission-mode", "auto"]
        argv = ClaudeCodeModule(self.cfg, self.runner).command(self.cfg.project("app"), {"session_id": "s", "was_busy": False}, True)
        self.assertEqual(argv[:5], ["claude", "--permission-mode", "auto", "--remote-control", "app · macbook"])
        self.assertEqual(argv[-2:], ["--resume", "s"])

    def test_server_side_abandon_keeps_its_work_aside(self):
        mini = self.hop("macmini")
        mini.state.update("app", owner="macmini", reason="failover")
        self.runner.sessions.add("nh-app")
        mini.abandon("app", "macbook")
        self.assertEqual(mini.owner("app"), "macbook")
        self.assertNotIn("nh-app", self.runner.sessions)
        self.assertEqual(len(list((self.tmp / "nh" / "backups").glob("app-*"))), 1)


class SleepBudgetTests(Base):
    """macOS gives the sleep hook ~30 s; a big transfer may not fit."""

    def test_too_slow_falls_back_to_the_last_complete_copy(self):
        self.runner.sessions.add("nh-app")
        hop = self.hop()
        hop.state.update("app", copied_at=time.time() - 120)
        self.runner.fail_rsync = True  # the transfer is cut short
        self.assertEqual(hop.on_sleep(), ["app"])
        receive = [c[-1] for c in self.runner.find(["ssh"]) if " receive " in c[-1]][-1]
        self.assertIn('"partial": true', receive)
        self.assertIn('"failover": true', receive)
        self.assertEqual(hop.owner("app"), "macmini")

    def test_without_any_copy_the_work_waits_here_and_restarts_on_wake(self):
        self.runner.sessions.add("nh-app")
        hop = self.hop()
        self.runner.fail_rsync = True
        self.assertEqual(hop.on_sleep(), [])
        self.assertEqual(hop.owner("app"), "macbook")
        self.assertTrue(hop.state.get("app")["paused_for_sleep"])
        self.assertNotIn("nh-app", self.runner.sessions)  # stopped before the transfer
        self.runner.fail_rsync = False
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mac-mini")}
        self.assertIn("app", hop.on_wake(attempts=1, wait=0))
        self.assertIn("nh-app", self.runner.sessions)  # running again here
        self.assertFalse(hop.state.get("app")["paused_for_sleep"])

    def test_deadline_is_passed_to_the_copies(self):
        self.runner.sessions.add("nh-app")
        self.cfg.sleep_budget_seconds = 0.5  # already spent: the copy is refused before it starts
        hop = self.hop()
        self.assertEqual(hop.on_sleep(), [])
        self.assertEqual(self.runner.find(["rsync"]), [])

    def test_watcher_sees_projects_added_after_it_started(self):
        self.cfg.machine = "macmini"
        self.cfg.peers = {"macbook": Peer(name="macbook", host="mbp")}
        self.cfg.save()
        mini = NodeHop(Config.load(), self.runner, State(self.tmp / "state-mini.json"))
        fresh = Config.load()
        fresh.projects["late"] = Project(name="late", path=str(self.proj))
        fresh.save()  # registered by `nodehop prepare`, another process
        mini.heartbeat("macbook", {"late": {"was_busy": True, "copied": True, "path": str(self.proj)}})
        seen = mini.state.peer("macbook")["last_seen"]
        self.assertEqual(mini.failover_tick(now=seen + 300), ["late"])

    def test_sleep_preempts_a_running_presync(self):
        from nodehop.state import _stop_sync_holder

        proc = subprocess.Popen(["sleep", "30"])
        try:
            owner = self.tmp / "owner"
            owner.write_text(f"{proc.pid} sync\n")
            self.assertTrue(_stop_sync_holder(owner))
            self.assertIsNotNone(proc.wait(timeout=5))
            owner.write_text(f"{os.getpid() + 999999} work\n")
            self.assertFalse(_stop_sync_holder(owner))  # only a sync is preempted
        finally:
            proc.kill()


class ReviewFixTests(Base):
    """Bugs found before the public launch: each one would lose, strand or duplicate work."""

    def two_projects(self):
        gone = self.tmp / "code" / "gone"  # protected, then deleted without `nodehop off`
        self.cfg.projects["gone"] = Project(name="gone", path=str(gone), module="command", command="true")
        return self.hop()

    def test_a_project_that_cannot_be_copied_does_not_silence_the_heartbeat(self):
        hop = self.two_projects()
        with self.assertRaises(RuntimeError) as failure:
            hop.sync("macmini")
        self.assertIn("gone", str(failure.exception))
        self.assertNotIn("app (", str(failure.exception))
        self.assertEqual(len(self.runner.find(["rsync"])), 2)  # app was copied all the same
        beat = [c[-1] for c in self.runner.find(["ssh"]) if " heartbeat " in c[-1]][-1]
        metas = json.loads(shlex.split(beat.split("; ", 1)[1])[-1])
        self.assertTrue(metas["app"]["copied"])
        self.assertFalse(metas["gone"]["copied"])
        self.assertIn("copied_at", hop.state.get("app"))
        self.assertNotIn("copied_at", hop.state.get("gone"))
        hop.sync("macmini")  # 30 s later: a plain heartbeat, no error

    def test_rsync_failure_on_one_project_still_beats(self):
        hop = self.hop()
        self.runner.fail_rsync = True
        with self.assertRaises(RuntimeError):
            hop.sync("macmini")
        self.assertTrue(any(" heartbeat " in c[-1] for c in self.runner.find(["ssh"])))

    def test_dotted_names_get_the_session_name_tmux_really_uses(self):
        from nodehop.modules.base import Module

        site = Project(name="example.com", path=str(self.proj))
        self.assertEqual(Module.session(site), "nh-example_com")
        self.cfg.projects = {"example.com": site}
        hop = self.hop()
        hop.start("example.com")
        self.assertEqual(self.runner.sessions, {"nh-example_com"})
        self.assertTrue(hop.stop("example.com"))
        self.assertEqual(self.runner.sessions, set())

    def test_attach_opens_the_session_of_a_dotted_name(self):
        self.cfg.projects = {"example.com": Project(name="example.com", path=str(self.proj))}
        self.cfg.save()
        with mock.patch("os.execvp", side_effect=SystemExit) as tmux, self.assertRaises(SystemExit):
            cli.main(["attach", "example.com"])
        self.assertEqual(tmux.call_args[0][1][-2:], ["-t", "=nh-example_com"])

    def test_names_that_would_share_a_session_or_escape_a_folder_are_refused(self):
        self.cfg.add_project("my.site", "/Users/a/my.site")
        with self.assertRaises(ConfigError):
            self.cfg.add_project("my_site", "/Users/a/my_site")
        for bad in ("", "..", "a/b", "-x"):
            with self.assertRaises(ConfigError):
                self.cfg.add_project(bad, "/Users/a/x")
        with self.assertRaises(ConfigError):
            self.hop("macmini").prepare("../x", "claude-code", "/Users/a/x", "/Users/a")

    def test_remote_paths_are_quoted_the_way_every_rsync_understands(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RSYNC_OLD_ARGS", None)
            self.runner.remote_path = "/Users/alice/My Code/été"
            self.hop().handoff(["app"], "macmini")
            self.assertEqual(os.environ.get("RSYNC_OLD_ARGS"), "1")  # rsync >= 3.2.4 would keep the quotes
        self.assertEqual(self.runner.find(["rsync"])[0][-1], "mac-mini:'/Users/alice/My Code/été/'")

    def test_first_copy_keeps_what_the_folder_already_held(self):
        self.cfg.workspace = str(self.tmp / "ws")
        there = self.tmp / "ws" / "fresh"
        there.mkdir(parents=True)
        (there / "unpushed.txt").write_text("only on the mini")
        where = self.hop("macmini").prepare("fresh", "claude-code", "/Users/a/fresh", "/Users/a")
        self.assertEqual((Path(where["backup"]) / "project" / "unpushed.txt").read_text(), "only on the mini")
        again = self.hop("macmini").prepare("fresh", "claude-code", "/Users/a/fresh", "/Users/a")
        self.assertNotIn("backup", again)  # known now: later copies are the normal flow
        empty = self.hop("macmini").prepare("other", "claude-code", "/Users/a/other", "/Users/a")
        self.assertNotIn("backup", empty)

    def test_backups_of_similar_names_are_left_alone(self):
        hop = self.hop()
        self.cfg.backups_keep = 1
        backups = self.tmp / "nh" / "backups"
        for other in ("app-web-20260101-000000", "app-from-macmini-20260101-000000"):
            (backups / other).mkdir(parents=True)
        hop.backup("app", "one")
        hop.backup("app", "two")
        left = sorted(p.name for p in backups.iterdir())
        self.assertEqual(len(left), 3)
        self.assertIn("app-web-20260101-000000", left)
        self.assertIn("app-from-macmini-20260101-000000", left)

    def lost_answer(self):
        """`receive` worked over there, but its answer never came back."""
        where = {"path": str(self.proj), "inbox": self.runner.remote_inbox, "owner": "macmini"}
        self.runner.answers += [(" receive ", 255, ""), (" prepare ", 0, json.dumps(where) + "\n")]

    def test_a_lost_answer_is_not_a_failed_handoff(self):
        self.runner.sessions.add("nh-app")
        self.lost_answer()
        hop = self.hop()
        self.assertEqual(hop.handoff(["app"], "macmini"), ["app"])
        self.assertEqual(hop.owner("app"), "macmini")
        self.assertNotIn("nh-app", self.runner.sessions)  # no second agent here
        self.assertEqual(sum(" receive " in c[-1] for c in self.runner.find(["ssh"])), 1)  # not sent twice

    def test_a_refusal_from_the_other_machine_is_still_a_failed_handoff(self):
        self.runner.sessions.add("nh-app")
        self.lost_answer()
        self.runner.answers[-2] = (" receive ", 1, "")  # it answered: no
        hop = self.hop()
        self.assertEqual(hop.handoff(["app"], "macmini"), [])
        self.assertEqual(hop.owner("app"), "macbook")
        self.assertIn("nh-app", self.runner.sessions)  # restarted here, as before

    def test_a_handoff_that_went_through_at_sleep_is_pulled_back_on_wake(self):
        self.runner.sessions.add("nh-app")
        hop = self.hop()
        self.runner.fail_rsync = True
        hop.on_sleep()
        self.assertTrue(hop.state.get("app")["paused_for_sleep"])
        self.runner.fail_rsync = False
        self.lost_answer()
        meta = {"path": str(self.proj), "session_id": "abc-123", "was_running": True, "was_busy": True}
        self.runner.answers.append((" release app ", 0, json.dumps(meta) + "\n"))
        self.assertEqual(hop.on_wake(attempts=1, wait=0), ["app"])
        self.assertTrue(any(" release app " in c[-1] for c in self.runner.find(["ssh"])))  # taken back, not restarted over it
        self.assertEqual(hop.owner("app"), "macbook")
        self.assertFalse(hop.state.get("app")["paused_for_sleep"])

    def test_a_fallback_is_settled_once_by_two_processes(self):
        claim = (" claims ", 0, json.dumps({"app": {"owner": "macmini", "reason": "failover"}}) + "\n")
        self.runner.answers.append(claim)
        first, second = self.hop(), self.hop()  # on-wake and the 30 s sync, each with its own view
        # The first one has decided "the server's version wins" and is pulling it back.
        first._record("app", owner="macmini", origin="macbook", reason="failover")
        self.assertEqual(second.owner("app"), "macbook")  # what the second one read before that
        self.assertEqual(second.reconcile("macmini"), [])  # it looks again before acting
        self.assertFalse((self.tmp / "nh" / "backups").exists())  # no backup of a half-copied tree
        self.assertFalse(any(" release " in c[-1] or " pause " in c[-1] for c in self.runner.find(["ssh"])))

    def test_merge_brief_names_the_right_conversation_folder(self):
        self.assertIn("/b/codex", NodeHop.conflict_brief("app", "macmini", None, "/b", ["codex"]))
        self.assertNotIn("conversation", NodeHop.conflict_brief("app", "macmini", None, "/b", []))


class SleepTests(Base):
    def test_on_sleep_only_on_primary(self):
        self.assertEqual(self.hop().on_sleep(), ["app"])
        self.runner.calls.clear()
        self.cfg.primary = "macbook"
        self.cfg.peers["macbook"] = Peer(name="macbook", host="x")
        self.assertEqual(self.hop("macmini").on_sleep(), [])


class StateTests(unittest.TestCase):
    def test_two_processes_do_not_undo_each_other(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"
            stale = State(path)              # e.g. a sync started before the wake-up pull
            fresh = State(path)
            fresh.update("ml", owner="macbook")
            stale.update("ml", copied_at=1)  # must not bring back an old owner
            stale.update_local(last_copy=2)
            final = State(path).get("ml")
            self.assertEqual(final["owner"], "macbook")
            self.assertEqual(final["copied_at"], 1)


class TrainHelperTests(unittest.TestCase):
    def test_batch_plan_keeps_the_effective_batch(self):
        from nodehop.train import batch_plan

        big = batch_plan(512, mb_per_sample=40, memory=24)
        small = batch_plan(512, mb_per_sample=40, memory=16)
        tiny = batch_plan(512, mb_per_sample=40, memory=1)
        self.assertEqual((big.micro, big.accum), (128, 4))
        self.assertEqual((small.micro, small.accum), (64, 8))
        for plan in (big, small, tiny):
            self.assertEqual(plan.micro * plan.accum, 512)
        self.assertLess(tiny.micro, small.micro)

    def test_checkpoints_are_atomic_and_pruned(self):
        from nodehop import train

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_MACHINE": "macbook"}):
            old = os.getcwd()
            os.chdir(d)
            try:
                job = train.Job("ck", keep=2)
                writer = lambda obj, path: Path(path).write_bytes(json.dumps(obj).encode())
                reader = lambda path: json.loads(Path(path).read_bytes())
                for step in (10, 20, 30):
                    job.save({"step": step}, step, writer=writer)
                self.assertEqual([p.name for p in sorted(Path("ck").iterdir())], ["ckpt-000000020.pt", "ckpt-000000030.pt"])
                state = job.load(reader=reader)
                self.assertEqual(state["step"], 30)
                self.assertEqual(state["_nodehop"]["machine"], "macbook")
                job.report(step=30, total=100)
                self.assertEqual(json.loads(Path(".nodehop/progress.json").read_text())["step"], 30)
            finally:
                os.chdir(old)

    def test_ctrl_c_asks_for_a_clean_stop(self):
        import signal as sig

        from nodehop import train

        with tempfile.TemporaryDirectory() as d:
            saved = sig.getsignal(sig.SIGINT)
            try:
                job = train.Job(os.path.join(d, "ck"))
                with contextlib.redirect_stdout(io.StringIO()):
                    os.kill(os.getpid(), sig.SIGINT)
                    time.sleep(0.05)
                self.assertTrue(job.stop_requested)
            finally:
                sig.signal(sig.SIGINT, saved)


class CommandModuleTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg.projects["app"].module = "command"
        self.cfg.projects["app"].command = ".venv/bin/python train.py"

    def test_starts_the_command_with_nodehop_on_the_path(self):
        self.hop().start("app")
        new = self.runner.find(["tmux", "new-session"])[0]
        self.assertIn("NODEHOP_MACHINE=macbook", new)
        self.assertTrue(any(a.startswith("PYTHONPATH=") for a in new))
        self.assertIn(".venv/bin/python train.py", new[-1])

    def test_the_last_line_shows_the_real_exit_code(self):
        project = self.cfg.project("app")
        module = self.hop().module(project)
        for command, code in (("true", 0), ("false", 1), ("(exit 3)", 3)):
            project.command = command
            sh, c, line = module.command(project, {}, resume=False)
            line = line.replace("; exec sleep 86400", "")  # what keeps the pane open
            shown = subprocess.run([sh, c, line], capture_output=True, text=True, timeout=10).stdout
            self.assertIn(f"[nodehop] command finished (exit {code})", shown)

    def test_stop_is_one_ctrl_c_then_waits_for_the_checkpoint(self):
        self.runner.sessions.add("nh-app")
        self.runner.pane = "[train] step 100"  # still running
        self.runner.quits_after = 99
        self.hop().stop("app")
        self.assertEqual(self.runner.ctrl_c["nh-app"], 1)  # never a second Ctrl-C (it would abort the save)
        self.assertEqual(len(self.runner.find(["tmux", "kill-session"])), 1)

    def test_stop_returns_as_soon_as_the_session_ends(self):
        # Linux: the Ctrl-C also ends the wrapping shell, so the whole session goes away.
        self.runner.sessions.add("nh-app")
        self.runner.pane = "[train] step 100"
        self.runner.quits_after = 1
        sleeps = []
        self.runner.sleep = sleeps.append
        self.hop().stop("app")
        self.assertLessEqual(sum(sleeps), 1.0)  # no 45 s grace wait
        self.assertEqual(self.runner.find(["tmux", "kill-session"]), [])

    def test_command_travels_and_finished_jobs_stay_finished(self):
        mini = self.hop("macmini")
        self.cfg.projects["app"].command = None
        mini.receive("app", "macbook", {"was_running": True, "was_busy": True, "command": "python t.py"})
        self.assertEqual(self.cfg.projects["app"].command, "python t.py")
        self.assertEqual(len(self.runner.find(["tmux", "new-session"])), 1)
        self.runner.sessions.clear()
        mini.receive("app", "macbook", {"was_running": True, "was_busy": False, "command": "python t.py"})
        self.assertEqual(len(self.runner.find(["tmux", "new-session"])), 1)  # finished: not restarted

    def test_progress_comes_from_the_training_report(self):
        (self.proj / ".nodehop").mkdir()
        (self.proj / ".nodehop" / "progress.json").write_text(json.dumps({"step": 1200, "total": 6000, "loss": 0.42, "time": time.time()}))
        info = self.hop().module(self.cfg.project("app")).progress(self.cfg.project("app"), 0)
        self.assertEqual(info["last_action"], "step 1200, total 6000, loss 0.42")


class OnboardTests(Base):
    def plan(self, cfg="saved", checks=None, skip=()):
        from nodehop import onboard

        with mock.patch.object(pairing, "tailnet_peers", return_value=[
                {"name": "Mac mini", "host": "mini.tail.ts.net", "os": "macOS", "online": True}]):
            return onboard.plan(self.runner, None if cfg is None else self.cfg, checks or [], skip=skip)

    def test_fresh_machine_starts_with_name_and_role(self):
        p = self.plan(cfg=None)
        self.assertFalse(p["complete"])
        self.assertEqual(p["next"]["id"], "machine")
        self.assertEqual([q["id"] for q in p["next"]["questions"]], ["role", "name"])

    def test_steps_follow_each_other(self):
        self.cfg.peers = {}
        self.assertEqual(self.plan()["next"]["id"], "pair")
        q = self.plan()["next"]["questions"][0]
        self.assertEqual(q["default"], "mini.tail.ts.net")  # Tailscale machines offered
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mini")}
        self.assertEqual(self.plan()["next"]["id"], "hooks")
        ok = [{"id": i, "status": "ok", "detail": "", "fix": ""} for i in ("lid-hooks", "pre-sync")]
        self.cfg.projects["app"].active = False
        self.assertEqual(self.plan(checks=ok)["next"]["id"], "projects")
        self.cfg.projects["app"].active = True
        step = self.plan(checks=ok)["next"]
        self.assertEqual(step["id"], "unattended")
        remote = next(q for q in step["questions"] if q["id"] == "remote")
        self.assertEqual(remote["default"], "no")  # Remote Control stays off unless the person says yes
        self.cfg.unattended = "acceptEdits"
        done = self.plan(checks=ok)
        self.assertTrue(done["complete"])
        self.assertIn("summary", done)

    def test_skipped_steps_do_not_block(self):
        self.cfg.peers = {"macmini": Peer(name="macmini", host="mini")}
        self.cfg.unattended = "default"
        p = self.plan(skip=["hooks"])
        self.assertEqual([s["status"] for s in p["steps"] if s["id"] == "hooks"], ["skipped"])
        self.assertTrue(p["complete"])

    def test_commands_are_filled_and_quoted(self):
        from nodehop.onboard import fill_command

        machine = {"command": "nodehop setup --name {name} {role_flag} --json",
                   "fill": {"role_flag": {"role=primary": "--primary", "role=server": ""}}}
        self.assertEqual(fill_command(machine, {"role": "server", "name": "mini"}), "nodehop setup --name mini --json")
        on = {"command": "nodehop on {path} {command_flag}",
              "fill": {"command_flag": {"kind=claude": "", "kind=command": "--command {command_line}"}}}
        self.assertEqual(fill_command(on, {"path": "/a b", "kind": "command", "command_line": "python t.py"}),
                         "nodehop on '/a b' --command 'python t.py'")
        hooks_step = {"command": "nodehop install-hooks --apply --json", "skip_if": {"go": "no"}}
        self.assertIsNone(fill_command(hooks_step, {"go": "no"}))

    def test_config_set_unattended_updates_claude_args(self):
        self.cfg.claude_args = ["--model", "sonnet", "--permission-mode", "plan"]
        self.cfg.save()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["config", "set", "unattended", "acceptEdits"]), 0)
            self.assertEqual(Config.load().claude_args, ["--model", "sonnet", "--permission-mode", "acceptEdits"])
            cli.main(["config", "set", "unattended", "default"])
            self.assertEqual(Config.load().claude_args, ["--model", "sonnet"])
            cli.main(["config", "set", "unattended", "auto"])
            self.assertEqual(Config.load().claude_args, ["--model", "sonnet", "--permission-mode", "auto"])
            self.assertEqual(cli.main(["config", "set", "failover_minutes", "3"]), 0)
        self.assertEqual(Config.load().failover_minutes, 3)
        self.assertEqual(cli.main(["config", "set", "nope", "1"]), 1)

    def test_apply_runs_what_needs_no_sudo(self):
        ran, left = hooks.apply(["launchctl bootstrap gui/501 x.plist", "sudo install -m 755 a b"], self.runner)
        self.assertEqual([r["command"] for r in ran], ["launchctl bootstrap gui/501 x.plist"])
        self.assertEqual(left, ["sudo install -m 755 a b"])
        self.assertEqual(self.runner.find(["sh", "-c"])[0][-1], "launchctl bootstrap gui/501 x.plist")


class CodexTests(Base):
    """Codex files sessions by date, not by project: only this project's travel."""

    def setUp(self):
        super().setUp()
        self.codex = self.tmp / "codex"
        env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex)})
        env.start()
        self.addCleanup(env.stop)
        self.cfg.projects["app"].module = "codex"
        self.mine = self.rollout("2026/12/04", "aaa", str(self.proj), [
            ("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Count to 80"}]}),
            ("response_item", {"type": "function_call", "name": "shell", "arguments": json.dumps({"command": ["bash", "-lc", "echo 12 >> n.txt"]})}),
            ("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "12 written."}]}),
        ])
        self.other = self.rollout("2026/12/03", "bbb", "/elsewhere", [])

    def rollout(self, day, sid, cwd, items):
        f = self.codex / "sessions" / day / f"rollout-{day.replace('/', '-')}T10-00-00-{sid}.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        lines = [{"timestamp": "2026-12-04T10:00:00.000Z", "type": "session_meta", "payload": {"id": sid, "cwd": cwd}},
                 {"timestamp": "2026-12-04T10:00:01.000Z", "type": "turn_context", "payload": {"cwd": cwd, "model": "m"}}]
        lines += [{"timestamp": "2026-12-04T10:00:02.000Z", "type": t, "payload": p} for t, p in items]
        f.write_text("".join(json.dumps(l) + "\n" for l in lines))
        return f

    def module(self):
        from nodehop.modules.codex import CodexModule

        return CodexModule(self.cfg, self.runner)

    def test_only_this_projects_sessions_are_staged(self):
        meta = self.module().snapshot(self.cfg.project("app"))
        self.assertEqual(meta["session_id"], "aaa")
        staged = [p.name for p in Path(meta["codex_stage"]).rglob("*.jsonl")]
        self.assertEqual(staged, [self.mine.name])  # never another project's conversation

    def test_receive_places_files_rewrites_paths_and_trust(self):
        from nodehop.modules import codex as cx

        old = "/Users/bob/code/my.app"
        inbox = NodeHop.inbox("app") / "codex" / "2026" / "12" / "04"
        inbox.mkdir(parents=True)
        (inbox / self.mine.name).write_text(self.mine.read_text().replace(str(self.proj), old))
        self.mine.unlink()
        self.hop("macmini").receive("app", "macbook", {"path": old, "trusted": True, "session_id": "aaa",
                                                        "was_running": True, "was_busy": True})
        placed = self.codex / "sessions" / "2026" / "12" / "04" / self.mine.name
        lines = [json.loads(l) for l in placed.read_text().splitlines()]
        self.assertEqual(lines[0]["payload"]["cwd"], str(self.proj))
        self.assertEqual(lines[1]["payload"]["cwd"], str(self.proj))
        self.assertTrue(cx.is_trusted(str(self.proj)))
        start = self.runner.find(["tmux", "new-session"])[0]
        self.assertEqual(start[start.index("resume"):start.index("resume") + 2], ["resume", "aaa"])
        self.assertIn("project folder is now", start[-1])

    def test_idle_agent_reopens_without_a_turn(self):
        argv = self.module().command(self.cfg.project("app"), {"session_id": "aaa", "was_busy": False}, True)
        self.assertEqual(argv, ["codex", "resume", "aaa"])
        self.cfg.codex_args = ["-c", 'model="x"']
        argv = self.module().command(self.cfg.project("app"), {"session_id": "aaa", "was_busy": True}, True)
        self.assertEqual(argv[:4], ["codex", "resume", "-c", 'model="x"'])
        self.assertEqual(argv[4], "aaa")

    def test_trust_does_not_override_the_persons_choice(self):
        from nodehop.modules import codex as cx

        cx.config_toml().parent.mkdir(parents=True, exist_ok=True)
        cx.config_toml().write_text('model = "m"\n\n[projects."/x"]\ntrust_level = "untrusted"\n')
        self.assertFalse(cx.mark_trusted("/x"))
        self.assertTrue(cx.mark_trusted("/y"))
        self.assertTrue(cx.is_trusted("/y"))
        self.assertFalse(cx.is_trusted("/x"))
        self.assertIn('model = "m"', cx.config_toml().read_text())

    def test_progress_and_busy(self):
        info = self.module().progress(self.cfg.project("app"), 0)
        self.assertEqual((info["actions"], info["messages"]), (1, 1))
        self.assertEqual(info["task"], "Count to 80")
        self.assertEqual(info["last_action"], "bash -lc echo 12 >> n.txt")
        self.runner.sessions.add("nh-app")
        self.runner.pane = "• Working (12s • esc to interrupt)"
        self.assertTrue(self.module().is_busy(self.cfg.project("app")))

    def test_unattended_sets_both_agents(self):
        self.cfg.codex_args = ["-c", 'model="x"', "-c", 'approval_policy="on-request"']
        self.cfg.save()
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["config", "set", "unattended", "acceptEdits"])
        cfg = Config.load()
        self.assertEqual(cfg.codex_args, ["-c", 'model="x"', "-c", 'approval_policy="never"', "-c", 'sandbox_mode="workspace-write"'])
        self.assertIn("acceptEdits", cfg.claude_args)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["config", "set", "unattended", "default"])
        self.assertEqual(Config.load().codex_args, ["-c", 'model="x"'])

    def test_on_with_agent_codex(self):
        self.cfg.save()
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(cli.NodeHop, "sync"):
            self.assertEqual(cli.main(["on", str(self.proj), "--agent", "codex"]), 0)
        self.assertEqual(Config.load().project("app").module, "codex")

    def test_doctor_checks_codex_only_where_it_matters(self):
        which = lambda tool, path=None: None if tool == "codex" else f"/usr/bin/{tool}"
        with mock.patch("shutil.which", side_effect=which):
            ids = {c["id"]: c for c in doctor.run_checks(self.cfg, self.runner, probe=lambda h: True, peers=False)}
        self.assertEqual(ids["tool:codex"]["status"], "fail")  # this machine has a Codex project
        self.cfg.projects["app"].module = "claude-code"
        with mock.patch("shutil.which", side_effect=which):
            ids = {c["id"]: c for c in doctor.run_checks(self.cfg, self.runner, probe=lambda h: True, peers=False)}
        self.assertNotIn("tool:codex", ids)  # not needed, not nagged about


class UninstallTests(Base):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        (self.home / ".ssh").mkdir(parents=True)
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True)
        for label in ("dev.nodehop.sync", "dev.nodehop.tmux"):
            (self.home / "Library" / "LaunchAgents" / f"{label}.plist").write_text("x")
        (self.home / "Library" / "LaunchAgents" / "com.other.plist").write_text("x")
        (self.home / ".sleep").write_text("#!/bin/sh\necho mine\n" + hooks.BEGIN + "\nnodehop on-sleep\n" + hooks.END + "\n")
        (self.home / ".wakeup").write_text("#!/bin/sh\n" + hooks.BEGIN + "\nnodehop on-wake\n" + hooks.END + "\n")
        (self.home / "Applications" / "NodeHop.app").mkdir(parents=True)
        (self.home / ".ssh" / "authorized_keys").write_text(
            "ssh-rsa MINE me@laptop\nrestrict ssh-ed25519 K nodehop-peer:macbook\n")
        self.cfg.ssh_key = str(self.home / ".ssh" / "nodehop_ed25519")
        (self.home / ".ssh" / "nodehop_ed25519").write_text("k")
        (self.home / ".ssh" / "nodehop_ed25519.pub").write_text("k")
        self.cfg.save()
        patch = mock.patch.object(Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)

    def run_it(self, **kw):
        from nodehop import uninstall

        with mock.patch("shutil.which", return_value=None):
            return uninstall.uninstall(self.runner, self.cfg, system="macos", say=lambda m: None, **kw)

    def test_removes_what_nodehop_added_and_nothing_else(self):
        report = self.run_it()
        la = self.home / "Library" / "LaunchAgents"
        self.assertEqual([p.name for p in la.iterdir()], ["com.other.plist"])
        self.assertEqual((self.home / ".sleep").read_text(), "#!/bin/sh\necho mine\n")  # the person's line stays
        self.assertFalse((self.home / ".wakeup").exists())  # NodeHop had created it
        self.assertFalse((self.home / "Applications" / "NodeHop.app").exists())
        self.assertEqual((self.home / ".ssh" / "authorized_keys").read_text(), "ssh-rsa MINE me@laptop\n")
        self.assertFalse((self.home / ".ssh" / "nodehop_ed25519").exists())
        self.assertFalse((self.tmp / "nh").exists())  # config, state, backups, logs
        self.assertTrue(self.proj.exists())  # projects are never touched
        self.assertTrue(self.runner.find(["tmux", "kill-server"]) or self.runner.find(["tmux", "-L"]))
        self.assertTrue(any("bootout" in c for c in [" ".join(c) for c in self.runner.find(["launchctl"])]))
        self.assertTrue(report["done"])

    def test_everywhere_uninstalls_peers_first_and_can_keep_the_key(self):
        self.run_it(everywhere=True, keep_key=True)
        first_ssh = next(i for i, c in enumerate(self.runner.calls) if c[0] == "ssh")
        self.assertIn("nodehop uninstall --yes --json", self.runner.calls[first_ssh][-1])
        kill = next(i for i, c in enumerate(self.runner.calls) if "kill-server" in c)
        self.assertLess(first_ssh, kill)
        self.assertTrue((self.home / ".ssh" / "nodehop_ed25519").exists())

    def test_everywhere_copes_with_an_older_nodehop_over_there(self):
        self.runner.answers.append(("python3 -m nodehop uninstall", 0, "{}"))  # the copy sent over
        self.runner.answers.append((" uninstall --yes --json", 2, "invalid choice: 'uninstall'"))  # its own, too old
        report = self.run_it(everywhere=True)
        self.assertIn("uninstalled on macmini", report["done"])
        self.assertTrue(any(c[0] == "rsync" and c[-1].endswith(".cache/nodehop-uninstall/") for c in self.runner.calls))

    def test_dry_run_changes_nothing(self):
        self.runner.dry_run = True
        self.run_it()
        self.assertTrue((self.home / "Applications" / "NodeHop.app").exists())
        self.assertTrue((self.tmp / "nh").exists())

    def test_needs_confirmation_without_a_terminal(self):
        self.assertEqual(cli.main(["uninstall"]), 1)
        self.assertTrue((self.tmp / "nh").exists())


class IconTests(unittest.TestCase):
    def test_png_is_valid(self):
        from nodehop.icon import write_png

        with tempfile.TemporaryDirectory() as d:
            data = write_png(Path(d) / "i.png", 32).read_bytes()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(data[12:16], b"IHDR")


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

    def test_bare_path_gets_homebrew_and_local_bin(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            cli.widen_path(["/opt/homebrew/bin", "$HOME/.local/bin"])
            parts = os.environ["PATH"].split(":")
        self.assertEqual(parts[:2], ["/opt/homebrew/bin", str(Path.home()) + "/.local/bin"])
        self.assertEqual(parts[-2:], ["/usr/bin", "/bin"])

    def test_on_and_off(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_HOME": d}):
            proj = Path(d) / "work" / "proj"
            proj.mkdir(parents=True)
            cli.main(["init", "--name", "mini"])  # not the primary: nothing to sync
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["on", str(proj)]), 0)
                self.assertTrue(Config.load().project("proj").active)
                self.assertEqual(cli.main(["off", str(proj / "sub" / "..")]), 0)
            self.assertFalse(Config.load().project("proj").active)
            self.assertEqual(cli.main(["off", "/nowhere"]), 1)

    def test_two_folders_with_the_same_name_stay_two_projects(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_HOME": d}):
            first, second = Path(d) / "clientA" / "api", Path(d) / "clientB" / "api"
            first.mkdir(parents=True)
            second.mkdir(parents=True)
            cli.main(["init", "--name", "mini"])
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["on", str(first)]), 0)
                self.assertEqual(cli.main(["on", str(second)]), 1)
                self.assertIn("--name", err.getvalue())
                self.assertEqual(Config.load().project("api").path, str(first.resolve()))
                self.assertEqual(cli.main(["project", "add", str(second)]), 1)
                self.assertEqual(cli.main(["on", str(second), "--name", "api-b"]), 0)
                self.assertEqual(cli.main(["on", str(first)]), 0)  # the same folder again: fine
            cfg = Config.load()
            self.assertEqual(cfg.project("api").path, str(first.resolve()))
            self.assertEqual(cfg.project("api-b").path, str(second.resolve()))

    def test_refuses_home_as_project(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NODEHOP_HOME": d}):
            cli.main(["init", "--name", "macbook"])
            self.assertEqual(cli.main(["project", "add", str(Path.home())]), 1)


class PathRemapTests(Base):
    def test_handoff_pushes_to_the_path_the_peer_chose(self):
        self.runner.remote_path = "/Users/alice/code/my.app"
        self.assertEqual(self.hop().handoff(["app"], "macmini"), ["app"])
        rsyncs = self.runner.find(["rsync"])
        self.assertEqual(rsyncs[0][-1], "mac-mini:/Users/alice/code/my.app/")
        mkdirs = [c for c in self.runner.find(["ssh"]) if "mkdir" in c[-1]]
        self.assertIn("/Users/alice/code/my.app", mkdirs[0][-1])

    def test_zsh_expansions_are_quoted(self):
        from nodehop.transport import quote

        self.assertEqual(quote("=nh-app"), "'=nh-app'")
        self.assertEqual(quote("~x"), "'~x'")
        self.assertEqual(quote("plain"), "plain")
        self.assertEqual(quote("a b"), "'a b'")

    def test_remote_path_with_spaces_is_quoted(self):
        self.runner.remote_path = "/Users/alice/My Code/app"
        self.hop().handoff(["app"], "macmini")
        self.assertEqual(self.runner.find(["rsync"])[0][-1], "mac-mini:'/Users/alice/My Code/app/'")

    def test_local_path_mirrors_sender_relative_to_home(self):
        home = str(Path.home())
        self.assertEqual(
            self.cfg.local_path_for("new", "/Users/someone/repos/new", "/Users/someone"),
            os.path.join(home, "repos", "new"),
        )
        self.assertEqual(self.cfg.local_path_for("x", "/opt/x", "/Users/someone"), os.path.join(home, "NodeHop", "x"))
        self.cfg.workspace = "/srv/work"
        self.assertEqual(self.cfg.local_path_for("new", "/Users/someone/repos/new", "/Users/someone"), "/srv/work/new")
        self.assertEqual(self.cfg.local_path_for("app", "/whatever", None), str(self.proj))  # known: kept

    def test_prepare_registers_unknown_project(self):
        self.cfg.workspace = str(self.tmp / "ws")
        where = self.hop("macmini").prepare("fresh", "claude-code", "/Users/a/fresh", "/Users/a")
        self.assertEqual(where["path"], str(self.tmp / "ws" / "fresh"))
        self.assertTrue(where["inbox"].endswith("inbox/fresh"))
        self.assertEqual(Config.load().project("fresh").path, where["path"])

    def test_receive_moves_session_and_rewrites_cwd(self):
        old_root = "/Users/bob/code/my.app"
        inbox = NodeHop.inbox("app") / "claude"
        inbox.mkdir(parents=True)
        lines = [
            {"type": "user", "cwd": old_root, "message": {"content": "see " + old_root}},
            {"type": "assistant", "cwd": old_root + "/src"},
            {"type": "summary"},
        ]
        (inbox / "abc-123.jsonl").write_text("".join(json.dumps(l) + "\n" for l in lines))
        hop = self.hop("macmini")
        hop.receive("app", "macbook", {"session_id": "abc-123", "was_running": True, "path": old_root})
        moved = self.claude_dir / "abc-123.jsonl"
        got = [json.loads(l) for l in moved.read_text().splitlines()]
        self.assertEqual(got[0]["cwd"], str(self.proj))
        self.assertEqual(got[1]["cwd"], str(self.proj) + "/src")
        self.assertEqual(got[0]["message"]["content"], "see " + old_root)  # content untouched
        self.assertEqual(got[2], {"type": "summary"})
        start = self.runner.find(["tmux", "new-session"])[0]
        self.assertIn("project folder is now " + str(self.proj), start[-1])

    def test_nested_cwd_and_trust_follow_the_project(self):
        old_root = "/Users/bob/code/my.app"
        inbox = NodeHop.inbox("app") / "claude"
        inbox.mkdir(parents=True)
        line = {"cwd": old_root, "wireIngestContext": {"toolu_1": {"cwd": old_root + "/x"}}}
        (inbox / "abc-123.jsonl").write_text(json.dumps(line) + "\n")
        settings = self.tmp / "claude" / ".claude.json"
        settings.write_text(json.dumps({"projects": {"/other": {"hasTrustDialogAccepted": True}}, "keep": 1}))
        self.hop("macmini").receive("app", "macbook", {"path": old_root, "trusted": True, "was_running": False})
        got = json.loads((self.claude_dir / "abc-123.jsonl").read_text())
        self.assertEqual(got["wireIngestContext"]["toolu_1"]["cwd"], str(self.proj) + "/x")
        data = json.loads(settings.read_text())
        self.assertTrue(data["projects"][str(self.proj)]["hasTrustDialogAccepted"])
        self.assertEqual(data["keep"], 1)
        self.assertTrue(data["projects"]["/other"]["hasTrustDialogAccepted"])

    def test_untrusted_folder_stays_untrusted(self):
        inbox = NodeHop.inbox("app") / "claude"
        inbox.mkdir(parents=True)
        (inbox / "abc-123.jsonl").write_text("{}\n")
        self.hop("macmini").receive("app", "macbook", {"path": str(self.proj), "trusted": False})
        self.assertFalse((self.tmp / "claude" / ".claude.json").exists())

    def test_progress_counts_actions_and_files_since_a_moment(self):
        from nodehop.modules.claude_code import ClaudeCodeModule

        def line(ts, content, kind="assistant"):
            return json.dumps({"type": kind, "timestamp": ts, "message": {"content": content}}) + "\n"

        (self.claude_dir / "abc-123.jsonl").write_text(
            line("2026-12-04T10:00:00.000Z", [{"type": "tool_use", "input": {}}])
            + line("2026-12-04T12:00:01.000Z", [{"type": "tool_use", "input": {}}])
            + line("2026-12-04T12:00:02.000Z", [{"type": "tool_use", "input": {}}])
            + line("2026-12-04T12:00:03.000Z", [{"type": "text", "text": "Done with 89."}])
        )
        os.utime(self.claude_dir / "abc-123.jsonl", (time.time() + 20, time.time() + 20))
        (self.proj / "new.txt").write_text("x")
        since = 1796385600.0  # 2026-12-04T12:00:00Z
        info = ClaudeCodeModule(self.cfg, self.runner).progress(self.cfg.project("app"), since)
        self.assertEqual(info["actions"], 2)
        self.assertEqual(info["last_message"], "Done with 89.")
        self.assertIn("new.txt", info["files"])

    def test_rewrite_is_noop_for_same_path(self):
        f = self.claude_dir / "abc-123.jsonl"
        before = f.read_text()
        self.assertEqual(rewrite_session_file(f, str(self.proj), str(self.proj)), 0)
        self.assertEqual(f.read_text(), before)

    def test_dry_run_handoff_changes_nothing(self):
        self.runner.dry_run = True
        self.hop().handoff(["app"], "macmini")
        self.assertEqual(self.hop().owner("app"), "macbook")
        prepare = [c for c in self.runner.find(["ssh"]) if " prepare " in c[-1]][0]
        self.assertIn("nodehop -n prepare", prepare[-1])


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        env = mock.patch.dict(os.environ, {"NODEHOP_HOME": str(self.tmp / "nh")})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = Config(machine="macbook", primary="macbook", ssh_key=str(self.tmp / "key"))
        (self.tmp / "key").write_text("private")
        (self.tmp / "key.pub").write_text("ssh-ed25519 AAAAC3Nz nodehop-macbook\n")
        self.auth = self.tmp / "ssh" / "authorized_keys"

    def test_token_roundtrip(self):
        token = pairing.make_token(self.cfg, ["macbook.tail.ts.net", "MacBook.local"])
        self.assertTrue(token.startswith("nodehop1:"))
        info = pairing.parse_token(token + "\n")
        self.assertEqual(info["name"], "macbook")
        self.assertEqual(info["key"], "ssh-ed25519 AAAAC3Nz")
        self.assertTrue(info["primary"])
        self.assertEqual(info["hosts"][0], "macbook.tail.ts.net")

    def test_bad_tokens(self):
        with self.assertRaises(ConfigError):
            pairing.parse_token("hello")
        broken = "nodehop1:" + base64.urlsafe_b64encode(b'{"name":"x"}').decode()
        with self.assertRaises(ConfigError):
            pairing.parse_token(broken)

    def test_token_values_are_checked(self):
        def parse(**changes):
            info = {"name": "macmini", "user": "alice", "hosts": ["mac-mini.local"], "key": "ssh-ed25519 AAAA", **changes}
            return pairing.parse_token("nodehop1:" + base64.urlsafe_b64encode(json.dumps(info).encode()).decode())

        self.assertEqual(parse(name="Mac mini", user="alice.b")["name"], "Mac mini")
        hosts = ["mac-mini.tailnet.ts.net", "100.64.0.1", "fd7a::1"]
        self.assertEqual(parse(hosts=hosts)["hosts"], hosts)
        refused = [{"user": "a b"}, {"hosts": ["a b"]}]
        for value in ("-x", "a\nb", 5):
            refused += [{"name": value}, {"user": value}, {"hosts": ["mac-mini.local", value]}]
        for changes in refused:
            with self.subTest(changes), self.assertRaisesRegex(ConfigError, "damaged token: .* cannot be a "):
                parse(**changes)

    def test_authorize_is_idempotent_and_keeps_other_keys(self):
        self.auth.parent.mkdir()
        self.auth.write_text("ssh-rsa MINE me@laptop\n")
        self.assertTrue(pairing.authorize("macmini", "ssh-ed25519 KEY1 whatever", path=self.auth))
        self.assertFalse(pairing.authorize("macmini", "ssh-ed25519 KEY1", path=self.auth))
        self.assertTrue(pairing.authorize("macmini", "ssh-ed25519 KEY2", path=self.auth))  # replaced
        lines = self.auth.read_text().splitlines()
        self.assertEqual(lines, ["ssh-rsa MINE me@laptop", "restrict ssh-ed25519 KEY2 nodehop-peer:macmini"])
        self.auth.write_text("ssh-rsa MINE me@laptop\nssh-ed25519 KEY3 nodehop-macmini\n")  # left by ssh-copy-id
        pairing.authorize("macmini", "ssh-ed25519 KEY3", path=self.auth)
        self.assertEqual(self.auth.read_text().splitlines(), ["ssh-rsa MINE me@laptop", "restrict ssh-ed25519 KEY3 nodehop-peer:macmini"])
        pairing.authorize("macmini", "ssh-ed25519 KEY2", path=self.auth)
        self.assertEqual(self.auth.stat().st_mode & 0o777, 0o600)
        self.assertTrue(pairing.is_authorized("macmini", path=self.auth))
        self.assertTrue(pairing.revoke("macmini", path=self.auth))
        self.assertEqual(self.auth.read_text(), "ssh-rsa MINE me@laptop\n")

    def test_authorize_rejects_garbage(self):
        with self.assertRaises(ConfigError):
            pairing.authorize("x", "not a key", path=self.auth)

    def test_pick_host_takes_first_reachable(self):
        self.assertEqual(pairing.pick_host(["a", "b", "c"], probe=lambda h: h != "a"), "b")
        self.assertIsNone(pairing.pick_host(["a"], probe=lambda h: False))

    def test_pair_command_both_ways(self):
        runner = FakeRunner(self.tmp)
        token = pairing.make_token(self.cfg, ["macbook.local"])
        self.cfg.machine, self.cfg.primary = "macmini", ""
        self.cfg.save()
        with mock.patch.object(pairing, "authorized_keys_path", return_value=self.auth), \
             mock.patch.object(pairing, "tcp_open", return_value=False), \
             mock.patch.object(pairing, "local_hosts", return_value=["macmini.local"]), \
             mock.patch.object(cli, "Runner", return_value=runner), \
             mock.patch("getpass.getuser", return_value="alice"):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["pair", token, "--json"]), 0)
        cfg = Config.load()
        self.assertEqual(cfg.primary, "macbook")  # learned from the token
        self.assertEqual(cfg.peer("macbook").host, "macbook.local")
        self.assertTrue(pairing.is_authorized("macbook", path=self.auth))
        with self.assertRaises(ConfigError):
            cli.run(["pair", pairing.make_token(cfg, ["x"])])  # own token


class DoctorTests(Base):
    def test_reports_failures_with_fixes(self):
        self.runner.peer_up = False
        self.cfg.ssh_key = str(self.tmp / "nokey")
        checks = doctor.run_checks(self.cfg, self.runner, probe=lambda h: False)
        by_id = {c["id"]: c for c in checks}
        self.assertEqual(by_id["ssh-server"]["status"], "ok")  # the primary needs no SSH server
        self.assertIn("not needed", by_id["ssh-server"]["detail"])
        self.assertEqual(by_id["ssh-key"]["status"], "fail")
        self.assertEqual(by_id["peer:macmini:reachable"]["status"], "fail")
        self.assertEqual(by_id["project:app"]["status"], "ok")
        self.assertFalse(doctor.healthy(checks))
        for c in checks:
            self.assertEqual(set(c), {"id", "status", "detail", "fix"})

    def test_always_on_machine_needs_ssh_server_with_headless_fix(self):
        self.cfg.machine = "macmini"
        for os_name, words in (("macos", "systemsetup -setremotelogin on"), ("linux", "systemctl enable --now ssh")):
            with mock.patch("nodehop.system.os_name", return_value=os_name):
                checks = doctor.run_checks(self.cfg, self.runner, probe=lambda h: False, peers=False)
            server = {c["id"]: c for c in checks}["ssh-server"]
            self.assertEqual(server["status"], "fail")
            self.assertIn(words, server["fix"])
            ids = [c["id"] for c in checks]
            self.assertIn("peer:macmini:authorized", ids)  # it must let the primary in
            self.assertFalse(any(i.endswith(":reachable") for i in ids))  # never calls the primary
            if os_name == "linux":
                self.assertIn("linger", ids)
            else:
                self.assertIn("gui-session", ids)

    def test_claude_never_opened_is_reported(self):
        settings = self.tmp / "claude" / ".claude.json"
        with mock.patch("shutil.which", side_effect=lambda t, path=None: f"/usr/bin/{t}"):
            settings.write_text(json.dumps({"oauthAccount": {}}))
            first = {c["id"]: c for c in doctor.run_checks(self.cfg, self.runner, probe=lambda h: True, peers=False)}
            settings.write_text(json.dumps({"hasCompletedOnboarding": True}))
            second = {c["id"]: c for c in doctor.run_checks(self.cfg, self.runner, probe=lambda h: True, peers=False)}
        self.assertEqual(first["claude-first-run"]["status"], "fail")
        self.assertIn("run `claude` once", first["claude-first-run"]["fix"])
        self.assertEqual(second["claude-first-run"]["status"], "ok")

    def test_no_config(self):
        checks = doctor.run_checks(None, self.runner, probe=lambda h: True)
        self.assertEqual(checks[1]["id"], "config")
        self.assertEqual(checks[1]["status"], "fail")


class DeployBase(Base):
    def setUp(self):
        super().setUp()
        self.cfg.peers, self.cfg.default_target = {}, None
        self.cfg.ssh_key = str(self.tmp / "key")
        (self.tmp / "key").write_text("private")
        (self.tmp / "key.pub").write_text("ssh-ed25519 LOCALKEY nodehop-macbook\n")
        self.cfg.save()
        remote_cfg = Config(machine="macmini", primary="", ssh_key=str(self.tmp / "rkey"))
        (self.tmp / "rkey.pub").write_text("ssh-ed25519 REMOTEKEY nodehop-macmini\n")
        with mock.patch("getpass.getuser", return_value="alice"):
            self.remote_token = pairing.make_token(remote_cfg, ["mac-mini.tail.ts.net"])
        self.auth = self.tmp / "ssh" / "authorized_keys"
        patches = [
            mock.patch.object(pairing, "authorized_keys_path", return_value=self.auth),
            mock.patch.object(pairing, "local_hosts", return_value=["macbook.tail.ts.net"]),
            mock.patch.object(pairing, "tcp_open", return_value=True),
        ]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)

    def answer(self, sub, rc=0, out=""):
        self.runner.answers.append((sub, rc, out))


class DeployTests(DeployBase):
    def test_full_deploy_installs_sets_up_and_pairs_both_ways(self):
        self.answer("invite --json", 1)
        self.answer("sh -c", 0, "pipx\n")
        self.answer(" setup ", 0, json.dumps({"machine": "macmini", "token": self.remote_token, "checks": []}))
        self.answer(" pair ", 0, json.dumps({"peer_reachable": True, "host": "macbook.tail.ts.net"}))
        report = deploy.deploy(self.cfg, self.runner, "alice@mac-mini.tail.ts.net", name="macmini")
        self.assertEqual(report["install"], "pipx")
        self.assertTrue(report["this_to_peer"])
        # the source went to the remote home, then setup ran as a secondary
        rsync = self.runner.find(["rsync"])[0]
        self.assertEqual(rsync[-1], "alice@mac-mini.tail.ts.net:.local/share/nodehop-src/")
        setup = [c[-1] for c in self.runner.find(["ssh"]) if " setup " in c[-1]][0]
        self.assertIn("--name macmini", setup)
        self.assertNotIn("--primary", setup)
        # this side knows the mini at the host that worked, and lets nobody in
        cfg = Config.load()
        self.assertEqual(cfg.peer("macmini").host, "mac-mini.tail.ts.net")
        self.assertEqual(cfg.peer("macmini").user, "alice")
        self.assertEqual(cfg.target(), "macmini")
        self.assertFalse(pairing.is_authorized("macmini", path=self.auth))
        # and the mini was handed this machine's token
        pair = [c[-1] for c in self.runner.find(["ssh"]) if " pair " in c[-1]][0]
        self.assertIn("nodehop1:", pair)

    def test_secondary_deploys_a_primary(self):
        self.cfg.primary = ""
        self.cfg.save()
        self.answer("invite --json", 1)
        self.answer("sh -c", 0, "wrapper\n")
        remote_cfg = Config(machine="macbook-pro", primary="macbook-pro", ssh_key=str(self.tmp / "rkey"))
        token = pairing.make_token(remote_cfg, ["mbp.tail.ts.net"])
        self.answer(" setup ", 0, json.dumps({"token": token}))
        self.answer(" pair ", 0, json.dumps({"peer_reachable": False}))
        report = deploy.deploy(self.cfg, self.runner, "me@mbp.tail.ts.net", name="macbook-pro")
        setup = [c[-1] for c in self.runner.find(["ssh"]) if " setup " in c[-1]][0]
        self.assertIn("--primary", setup)
        self.assertEqual(Config.load().primary, "macbook-pro")
        self.assertTrue(pairing.is_authorized("macbook-pro", path=self.auth))  # the primary may come in
        self.assertTrue(report["this_to_peer"])

    def test_keeps_existing_remote_name(self):
        self.answer("invite --json", 0, json.dumps({"machine": "mini", "token": self.remote_token}))
        self.answer("sh -c", 0, "pipx\n")
        self.answer(" setup ", 0, json.dumps({"token": self.remote_token}))
        self.answer(" pair ", 0, json.dumps({"peer_reachable": True}))
        deploy.deploy(self.cfg, self.runner, "alice@mac-mini.tail.ts.net", name="other")
        setup = [c[-1] for c in self.runner.find(["ssh"]) if " setup " in c[-1]][0]
        self.assertNotIn("--name", setup)

    def test_no_access_without_terminal_explains_the_one_human_step(self):
        self.answer(" true", 255)
        with self.assertRaises(deploy.DeployError) as ctx:
            deploy.deploy(self.cfg, self.runner, "alice@mac-mini.tail.ts.net")
        self.assertIn("ssh-copy-id -i", str(ctx.exception))
        self.assertEqual(self.runner.find(["rsync"]), [])
        self.assertEqual(self.runner.find(["ssh-copy-id"]), [])

    def test_interactive_first_contact_uses_ssh_copy_id(self):
        self.answer(" true", 255)
        with self.assertRaises(deploy.DeployError):
            deploy.deploy(self.cfg, self.runner, "alice@mac-mini.tail.ts.net", interactive=True, say=lambda m: None)
        copy = self.runner.find(["ssh-copy-id"])[0]
        self.assertIn(str(self.tmp / "key.pub"), copy)

    def test_bundle_is_installable(self):
        bundle = deploy.make_bundle()
        self.addCleanup(lambda: __import__("shutil").rmtree(bundle, ignore_errors=True))
        self.assertTrue((bundle / "nodehop" / "cli.py").exists())
        self.assertIn("nodehop.cli:main", (bundle / "pyproject.toml").read_text())
        self.assertTrue(os.access(bundle / "bin" / "nodehop", os.X_OK))
        self.assertFalse(list(bundle.rglob("__pycache__")))
        out = subprocess.run(
            [sys.executable, "-m", "nodehop", "--version"], capture_output=True, text=True, cwd=bundle
        )
        self.assertIn("nodehop", out.stdout)

    def test_names_and_destinations(self):
        self.assertEqual(pairing.suggested_name("Mac mini de Alice"), "mac-mini-de-alice")
        self.assertEqual(deploy.split_destination("a@b.c"), ("a", "b.c", None))
        self.assertEqual(deploy.split_destination("a@127.0.0.1:2222"), ("a", "127.0.0.1", 2222))
        with mock.patch("getpass.getuser", return_value="me"):
            self.assertEqual(deploy.split_destination("host"), ("me", "host", None))
        with self.assertRaises(ConfigError):
            deploy.split_destination("a@b:port")

    def test_custom_ssh_port_is_used_everywhere(self):
        from nodehop.transport import SSHTransport

        t = SSHTransport(Peer(name="vm", host="127.0.0.1", user="me", port=2222), self.runner, [])
        t.remote(["true"])
        t.push_dir(self.proj, "/x", delete=False)
        ssh, rsync = self.runner.find(["ssh"])[0], self.runner.find(["rsync"])[0]
        self.assertEqual(ssh[ssh.index("-p") + 1], "2222")
        self.assertIn("-p 2222", rsync[rsync.index("-e") + 1])

    def test_a_second_server_does_not_steal_the_default(self):
        self.cfg.default_target = "macmini"
        self.cfg.peers["macmini"] = Peer(name="macmini", host="mini")
        self.cfg.save()
        vm = Config(machine="vm", primary="", ssh_key=str(self.tmp / "rkey"))
        with mock.patch("getpass.getuser", return_value="alice"):
            vm_token = pairing.make_token(vm, ["127.0.0.1"])
        self.answer("invite --json", 1)
        self.answer("sh -c", 0, "pipx\n")
        self.answer(" setup ", 0, json.dumps({"token": vm_token}))
        self.answer(" pair ", 0, json.dumps({}))
        deploy.deploy(self.cfg, self.runner, "alice@127.0.0.1:2222", name="vm")
        cfg = Config.load()
        self.assertEqual(cfg.default_target, "macmini")  # lid close still goes to the Mac mini
        self.assertEqual(cfg.peer("vm").port, 2222)


class TailscaleTests(Base):
    def test_peers_from_status(self):
        status = {
            "BackendState": "Running",
            "Self": {"DNSName": "mbp.tail.ts.net."},
            "Peer": {
                "a": {"HostName": "iPhone", "DNSName": "iphone.tail.ts.net.", "OS": "iOS", "Online": False},
                "b": {"HostName": "Mac mini", "DNSName": "mini.tail.ts.net.", "OS": "macOS", "Online": True},
            },
        }
        self.runner.run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, json.dumps(status), "")
        peers = pairing.tailnet_peers(self.runner)
        self.assertEqual([p["host"] for p in peers], ["mini.tail.ts.net", "iphone.tail.ts.net"])
        self.assertEqual(pairing.local_hosts(self.runner)[0], "mbp.tail.ts.net")


class WizardTests(DeployBase):
    def test_wizard_primary_picks_tailnet_machine_and_deploys(self):
        os.remove(Config.path())
        answers = iter(["macbook", "alice", "macmini"])
        picks = iter([0, 0])  # Primary, then the first tailnet machine
        peers = [{"name": "Mac mini de Alice", "host": "mac-mini.tail.ts.net", "os": "macOS", "online": True}]
        fake_report = {"peer": "macmini", "install": "pipx", "this_to_peer": True, "peer_to_this": True}
        with mock.patch.object(cli.ui, "ask", side_effect=lambda q, d=None: next(answers)), \
             mock.patch.object(cli.ui, "select", side_effect=lambda *a, **k: next(picks)), \
             mock.patch.object(cli.ui, "confirm", return_value=True), \
             mock.patch.object(pairing, "tailnet_peers", return_value=peers), \
             mock.patch.object(pairing, "ensure_key"), \
             mock.patch.object(cli.deploy, "deploy", return_value=fake_report) as dep, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.wizard(self.runner), 0)
        cfg = Config.load()
        self.assertEqual((cfg.machine, cfg.primary), ("macbook", "macbook"))
        args, kwargs = dep.call_args
        self.assertEqual(args[2], "alice@mac-mini.tail.ts.net")
        self.assertEqual(kwargs["name"], "macmini")
        self.assertTrue(kwargs["interactive"])


class PullTests(Base):
    """The primary takes its work back itself: the other machine never connects to it."""

    def setUp(self):
        super().setUp()
        self.hop_ = self.hop()
        self.hop_.state.update("app", owner="macmini", origin="macbook", reason="sleep")
        meta = {
            "path": "/Users/alice/code/my.app",
            "session_id": "abc-123",
            "claude_dir": "/Users/alice/.claude/projects/-Users-alice-code-my-app",
            "was_running": True,
            "home": "/Users/alice",
        }
        self.runner.answers.append((" release app ", 0, json.dumps(meta) + "\n"))

    def test_pull_copies_back_and_resumes_here(self):
        self.assertEqual(self.hop_.pull(["app"]), ["app"])
        rsyncs = self.runner.find(["rsync"])
        self.assertEqual(rsyncs[0][-2:], ["mac-mini:/Users/alice/code/my.app/", f"{self.proj}/"])
        self.assertIn("--delete-after", rsyncs[0])
        self.assertTrue(rsyncs[1][-1].endswith("inbox/app/claude/"))
        remote = [c[-1] for c in self.runner.find(["ssh"])]
        self.assertTrue(any(" released app --to macbook" in c for c in remote))
        self.assertEqual(self.hop_.owner("app"), "macbook")
        start = self.runner.find(["tmux", "new-session"])[0]
        self.assertIn("project folder is now", start[-1])  # path moved back from /Users/alice
        self.assertNotIn("sleep", self.hop_.state.get("app")["reason"])

    def test_failed_copy_restarts_it_over_there(self):
        self.runner.fail_rsync = True
        self.assertEqual(self.hop_.pull(["app"]), [])
        self.assertEqual(self.hop_.owner("app"), "macmini")
        remote = [c[-1] for c in self.runner.find(["ssh"])]
        self.assertTrue(any(" start app --resume" in c for c in remote))
        self.assertFalse(any(" released " in c for c in remote))

    def test_wake_retries_until_the_other_machine_answers(self):
        tries = {"n": 0}
        real_run = self.runner.run

        def flaky(argv, **kw):
            if argv[0] == "ssh" and " ping" in argv[-1]:
                tries["n"] += 1
                self.runner.peer_up = tries["n"] >= 3
            return real_run(argv, **kw)

        self.runner.run = flaky
        self.assertEqual(self.hop_.on_wake(attempts=5, wait=0), ["app"])
        self.assertEqual(tries["n"], 3)

    def test_manual_handoffs_are_not_pulled_back(self):
        self.hop_.state.update("app", reason="manual")
        self.assertEqual(self.hop_.away_from_home(), [])
        self.assertEqual(self.hop_.on_wake(attempts=1), [])

    def test_release_stops_and_describes_without_giving_up_ownership(self):
        mini = self.hop("macmini")
        mini.state.update("app", owner="macmini")
        self.runner.sessions.add("nh-app")
        meta = mini.release("app", "macbook")
        self.assertTrue(meta["was_running"])
        self.assertEqual(meta["session_id"], "abc-123")
        self.assertNotIn("nh-app", self.runner.sessions)
        self.assertEqual(mini.owner("app"), "macmini")  # until `released`
        mini.released("app", "macbook")
        self.assertEqual(mini.owner("app"), "macbook")


class PlatformTests(Base):
    def test_server_gets_the_fallback_watcher(self):
        with mock.patch.object(Path, "home", return_value=self.tmp), mock.patch.object(hooks, "_lingering", return_value=True):
            _, already = hooks.install("/x/nodehop", False, ["$HOME/.local/bin"], system="linux")
        self.assertFalse(any("enable-linger" in t for t in already))  # nothing to ask when already on
        with mock.patch.object(Path, "home", return_value=self.tmp), mock.patch.object(hooks, "_lingering", return_value=False):
            written, todo = hooks.install("/x/nodehop", False, ["$HOME/.local/bin"], system="linux")
        unit = (self.tmp / ".config/systemd/user/nodehop-watch.service").read_text()
        self.assertIn("ExecStart=/x/nodehop watch", unit)
        self.assertIn("Restart=always", unit)
        self.assertTrue(any("enable-linger" in t for t in todo))
        with mock.patch.object(Path, "home", return_value=self.tmp):
            written, todo = hooks.install("/x/nodehop", False, ["$HOME/.local/bin"], system="macos")
        self.assertTrue(written[0].endswith("dev.nodehop.watch.plist"))

    def test_linux_primary_hooks(self):
        with mock.patch.object(Path, "home", return_value=self.tmp), mock.patch("getpass.getuser", return_value="me"):
            written, todo = hooks.install("/home/me/.local/bin/nodehop", True, ["$HOME/.local/bin"], 120, system="linux")
        timer = (self.tmp / ".config/systemd/user/nodehop-sync.timer").read_text()
        self.assertIn("OnUnitActiveSec=120s", timer)
        script = (self.tmp / ".config/nodehop/system-sleep-hook").read_text()
        self.assertIn("pre/*) runuser -u me --", script)
        self.assertIn("on-wake", script)
        self.assertTrue(any(t.startswith("sudo install -m 755") and "system-sleep/nodehop" in t for t in todo))

    def test_macos_agents_start_in_the_graphical_session(self):
        real_run = self.runner.run

        def no_agent_yet(argv, **kw):
            if argv[:2] == ["launchctl", "print"]:
                self.runner.calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 113, "", "not found")
            return real_run(argv, **kw)

        self.runner.run = no_agent_yet
        with mock.patch("nodehop.modules.base.os_name", return_value="macos"), \
             mock.patch.object(Path, "home", return_value=self.tmp):
            self.hop().start("app")
        plist = self.tmp / "Library/LaunchAgents/dev.nodehop.tmux.plist"
        import plistlib
        data = plistlib.loads(plist.read_bytes())
        self.assertEqual(data["ProgramArguments"][1:], ["-L", "nodehop", "-D"])
        self.assertTrue(data["KeepAlive"])
        boot = self.runner.find(["launchctl", "bootstrap"])[0]
        self.assertEqual(boot[-1], str(plist))
        self.assertTrue(self.runner.find(["tmux", "new-session"]))

    def test_linux_agents_start_outside_the_ssh_session(self):
        with mock.patch("nodehop.modules.base.has_systemd_run", return_value=True):
            self.hop().start("app")
        scoped = self.runner.find(["systemd-run"])[-1]
        self.assertEqual(scoped[:4], ["systemd-run", "--user", "--scope", "--quiet"])
        self.assertIn("tmux", scoped)
        self.assertIn("nh-app", self.runner.sessions)


if __name__ == "__main__":
    unittest.main()
