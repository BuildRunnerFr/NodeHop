"""Desktop side of NodeHop: notifications with its own icon, and a window to settle a conflict.

- macOS: a tiny NodeHop.app (a JavaScript for Automation applet built with the
  system's `osacompile`, carrying NodeHop's icon) posts the notifications, so
  they show NodeHop's logo, and opens a native window (NSAlert: a bar per
  machine, a button per choice). It then runs `nodehop resolve --keep …` itself.
- Linux: `notify-send` with action buttons when the notification server
  supports them, `zenity` otherwise, and a plain notification as a last resort.

Everything is best-effort: without a desktop, `nodehop resolve` in a terminal
does the same.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from nodehop.config import home_dir
from nodehop.icon import ensure_icons
from nodehop.system import os_name

APP_VERSION = "6"  # bump to rebuild the applet when its script changes

# JavaScript for Automation (built into macOS): a native window (NSAlert) with
# NodeHop's icon, one bar per machine and one button per choice.
APPLET_JS = r"""
ObjC.import('Cocoa');

const NODEHOP = __NODEHOP__;

function readRequest() {
  const path = $.NSHomeDirectory().js + '/.config/nodehop/ui/request.json';
  const s = $.NSString.stringWithContentsOfFileEncodingError(path, $.NSUTF8StringEncoding, null);
  if (!s || s.isNil()) return null;
  return JSON.parse(s.js);
}

function label(text, x, y, w, h, size, bold, grey) {
  const f = $.NSTextField.labelWithString(text);
  f.font = bold ? $.NSFont.boldSystemFontOfSize(size) : $.NSFont.systemFontOfSize(size);
  if (grey) f.textColor = $.NSColor.secondaryLabelColor;
  f.frame = $.NSMakeRect(x, y, w, h);
  return f;
}

function sidesView(sides) {
  const W = 440, ROW = 50;
  const view = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, W, sides.length * ROW + 6));
  const most = Math.max(1, ...sides.map(s => s.actions));
  sides.forEach((s, i) => {
    const y = (sides.length - 1 - i) * ROW + 6;
    view.addSubview(label(s.name, 0, y + 24, 170, 18, 13, true, false));
    view.addSubview(label(s.state, 0, y + 4, 170, 16, 11, false, true));
    const bar = $.NSLevelIndicator.alloc.initWithFrame($.NSMakeRect(180, y + 27, W - 180, 12));
    bar.levelIndicatorStyle = $.NSLevelIndicatorStyleContinuousCapacity;
    bar.minValue = 0;
    bar.maxValue = most;
    bar.doubleValue = s.actions;
    bar.warningValue = most + 1;
    bar.criticalValue = most + 1;
    view.addSubview(bar);
    view.addSubview(label(s.detail, 180, y + 4, W - 180, 16, 11, false, true));
  });
  return view;
}

function shellQuote(t) { return "'" + String(t).replace(/'/g, "'\\''") + "'"; }

function run() {
  const req = readRequest();
  if (!req) return;
  const sa = Application.currentApplication();
  sa.includeStandardAdditions = true;
  if (req.kind === 'notify') {
    sa.displayNotification(req.message, {withTitle: 'NodeHop', subtitle: req.title});
    delay(1);
    return;
  }
  sa.displayNotification('Choose which version to keep', {withTitle: 'NodeHop', subtitle: req.title});
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyRegular);
  app.activateIgnoringOtherApps(true);
  const alert = $.NSAlert.alloc.init;
  alert.messageText = req.title;
  alert.informativeText = req.message;
  alert.accessoryView = sidesView(req.sides);
  req.choices.forEach(c => alert.addButtonWithTitle(c.label));
  alert.addButtonWithTitle('Later');
  alert.window.level = $.NSFloatingWindowLevel;
  const index = alert.runModal - 1000;
  if (index < 0 || index >= req.choices.length) return;
  const choice = req.choices[index];
  try {
    sa.doShellScript(shellQuote(NODEHOP) + ' resolve ' + shellQuote(req.project) + ' --keep ' + choice.key + ' 2>&1');
    sa.displayNotification(choice.label + ': done', {withTitle: 'NodeHop', subtitle: req.project});
  } catch (e) {
    const err = $.NSAlert.alloc.init;
    err.messageText = 'NodeHop could not apply this choice';
    err.informativeText = String(e);
    err.runModal;
  }
}
"""


def ui_dir() -> Path:
    return home_dir() / "ui"


def app_path() -> Path:
    return Path.home() / "Applications" / "NodeHop.app"


def nodehop_command() -> str:
    exe = shutil.which("nodehop") or os.path.abspath(sys.argv[0])
    return shlex.quote(exe)


def ensure_app() -> Optional[Path]:
    """macOS: build (or rebuild) NodeHop.app. Returns its path, or None if it cannot be built."""
    if os_name() != "macos" or not shutil.which("osacompile"):
        return None
    app = app_path()
    stamp = app / "Contents" / "Resources" / "nodehop-version"
    if stamp.exists() and stamp.read_text().strip() == APP_VERSION:
        return app
    ui_dir().mkdir(parents=True, exist_ok=True)
    script = ui_dir() / "NodeHop.js"
    exe = shutil.which("nodehop") or os.path.abspath(sys.argv[0])
    script.write_text(APPLET_JS.replace("__NODEHOP__", json.dumps(exe)))
    app.parent.mkdir(parents=True, exist_ok=True)
    if app.exists():
        shutil.rmtree(app)
    if subprocess.run(["osacompile", "-l", "JavaScript", "-o", str(app), str(script)], capture_output=True).returncode != 0:
        return None
    icns = ensure_icons().get("icns")
    plist = app / "Contents" / "Info.plist"
    if icns:
        shutil.copy(icns, app / "Contents" / "Resources" / "applet.icns")
        # Recent osacompile also puts the default icon in Assets.car, which wins over applet.icns.
        (app / "Contents" / "Resources" / "Assets.car").unlink(missing_ok=True)
        subprocess.run(["plutil", "-remove", "CFBundleIconName", str(plist)], capture_output=True)
    subprocess.run(["plutil", "-replace", "CFBundleIdentifier", "-string", "dev.nodehop.app", str(plist)], capture_output=True)
    subprocess.run(["plutil", "-replace", "CFBundleName", "-string", "NodeHop", str(plist)], capture_output=True)
    stamp.write_text(APP_VERSION + "\n")
    # Changing the bundle invalidates the applet's signature: sign it again (ad hoc, local use).
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)], capture_output=True)
    subprocess.run(["touch", str(app)], capture_output=True)
    return app


def _write_request(request: dict) -> None:
    ui_dir().mkdir(parents=True, exist_ok=True)
    tmp = ui_dir() / "request.tmp"
    tmp.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ui_dir() / "request.json")


def notify(title: str, message: str) -> bool:
    """A notification with NodeHop's icon. Returns False if nothing could be shown."""
    try:
        if os_name() == "macos":
            app = ensure_app()
            if app:
                _write_request({"kind": "notify", "title": title, "message": message})
                # -n: a fresh instance each time, even if a conflict window is still open
                return subprocess.run(["open", "-n", "-g", str(app)], capture_output=True).returncode == 0
            safe = message.replace('"', "'")
            return subprocess.run(["osascript", "-e", f'display notification "{safe}" with title "NodeHop"'],
                                  capture_output=True).returncode == 0
        if os_name() == "linux" and shutil.which("notify-send"):
            png = ensure_icons()["png"]
            return subprocess.run(["notify-send", "--app-name=NodeHop", f"--icon={png}", f"NodeHop · {title}", message],
                                  capture_output=True).returncode == 0
    except OSError:
        pass
    return False


# ---- conflict window ------------------------------------------------------------
def choices(report: dict) -> List[Tuple[str, str]]:
    here, there = report["here"]["machine"], report["there"]["machine"]
    return [
        ("here", f"Keep {here}"),
        ("there", f"Keep {there}"),
        ("merge", f"Keep {here} + {there}'s work"),
    ]


def _ago(ts: Optional[float], now: float) -> str:
    if not ts:
        return "—"
    secs = max(0, int(now - ts))
    if secs < 90:
        return f"{secs} s ago"
    if secs < 5400:
        return f"{secs // 60} min ago"
    return f"{secs // 3600} h ago"


def _clock(ts: Optional[float]) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


def side_lines(p: dict, since: float, now: float) -> List[Tuple[str, str]]:
    """(label, value) rows describing what one agent did since `since`."""
    if p.get("busy"):
        state = "working right now"
    elif p.get("running"):
        state = "open, waiting at its prompt"
    else:
        state = "paused (stopped by NodeHop, nothing lost)"
    rows = [("Status", state)]
    if p.get("task"):
        task = " ".join(p["task"].split())
        rows.append(("Task", "“" + (task[:110] + "…" if len(task) > 110 else task) + "”"))
    tools, msgs = p.get("tool_calls", p.get("actions")) or 0, p.get("messages") or 0
    if tools or msgs:
        span = ""
        if p.get("first_activity") and p.get("last_activity"):
            minutes = max(1, round((p["last_activity"] - p["first_activity"]) / 60))
            span = f", over {minutes} min ({_clock(p['first_activity'])} → {_clock(p['last_activity'])})"
        rows.append((f"Since {_clock(since)}", f"{tools} actions (commands, file edits), {msgs} replies{span}"))
    else:
        rows.append((f"Since {_clock(since)}", "did nothing"))
    if p.get("last_action"):
        rows.append(("Last action", f"{p['last_action']}  ({_ago(p.get('last_activity'), now)})"))
    details = p.get("file_details") or [{"path": f, "lines": None} for f in p.get("files") or []]
    if details:
        shown = ", ".join(d["path"] + (f" ({d['lines']} lines)" if d.get("lines") is not None else "") for d in details)
        more = (p.get("files_count") or 0) - len(details)
        rows.append(("Files changed", shown + (f" and {more} more" if more > 0 else "")))
    else:
        rows.append(("Files changed", "none"))
    if p.get("last_message"):
        msg = " ".join(p["last_message"].split())
        rows.append(("Last words", "“" + (msg[:110] + "…" if len(msg) > 110 else msg) + "”"))
    return rows


def headline(report: dict) -> str:
    there, here = report["there"]["machine"], report["here"]["machine"]
    copy = report.get("copy_time")
    return (f"{there} took over at {_clock(report['since'])}" + (f", from a copy taken at {copy}" if copy else "")
            + f", while {here} kept working. Both did some of the work since.")


def dialog_text(report: dict) -> str:
    now = time.time()
    out = [headline(report), ""]
    for key in ("here", "there"):
        p = report[key]
        out.append(("▶ " + p["machine"] + (" (this Mac)" if key == "here" else "")).upper())
        for label, value in side_lines(p, report["since"], now):
            out.append(f"{label}: {value}")
        out.append("")
    out.append(f"The version you do not keep is saved in a backup folder, nothing is deleted.")
    return "\n".join(out)


def short_side(p: dict, now: float, here: bool) -> dict:
    tools = p.get("tool_calls", p.get("actions")) or 0
    if p.get("busy"):
        state = "● working now"
    elif p.get("running"):
        state = "● open, idle"
    else:
        state = "⏸ paused by NodeHop"
    detail = f"{tools} actions" + (f" · last one {_ago(p.get('last_activity'), now)}" if p.get("last_activity") else "")
    return {"name": p["machine"] + (" · this Mac" if here else ""), "state": state, "actions": tools, "detail": detail}


def window_request(report: dict) -> dict:
    """What the conflict window shows: a title, one sentence, a bar per machine, the choices."""
    now = time.time()
    here, there = report["here"]["machine"], report["there"]["machine"]
    return {
        "kind": "ask",
        "project": report["project"],
        "title": f"Two agents worked on {report['project']} at the same time",
        "message": f"{there} took over at {_clock(report['since'])} while {here} kept going. "
                   f"Keep one: the other is saved in a backup.",
        "sides": [short_side(report["here"], now, True), short_side(report["there"], now, False)],
        "choices": [{"key": k, "label": label} for k, label in choices(report)],
    }


def ask_conflict(report: dict) -> bool:
    """Show the conflict window (macOS app, or Linux notification/zenity). Non-blocking."""
    title = f"Two agents on {report['project']}"
    try:
        if os_name() == "macos":
            app = ensure_app()
            if not app:
                return False
            _write_request(window_request(report))
            return subprocess.run(["open", "-n", str(app)], capture_output=True).returncode == 0
        if os_name() == "linux":
            # Waiting for a click blocks: let a detached `nodehop gui-ask` do it.
            subprocess.Popen(["nodehop", "gui-ask", report["project"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except OSError:
        pass
    return False


def linux_choose(report: dict) -> Optional[str]:
    """Linux, blocking: a notification with buttons, or a zenity list. Returns here/there/merge or None."""
    title = f"Two agents worked in parallel on {report['project']}"
    opts = choices(report)
    png = str(ensure_icons()["png"])
    if shutil.which("notify-send"):
        help_text = subprocess.run(["notify-send", "--help"], capture_output=True, text=True).stdout
        if "--action" in help_text:
            argv = ["notify-send", "--app-name=NodeHop", f"--icon={png}", "--wait", "--urgency=critical"]
            argv += [f"--action={k}={label}" for k, label in opts]
            argv += [title, headline(report)]
            picked = subprocess.run(argv, capture_output=True, text=True).stdout.strip()
            return picked if picked in dict(opts) else None
    if shutil.which("zenity"):
        argv = ["zenity", "--list", "--title=NodeHop", f"--window-icon={png}", "--width=720", "--height=520",
                f"--text={window_request(report)['message']}", "--column=key", "--column=Choice", "--hide-column=1",
                "--print-column=1", "--ok-label=Apply", "--cancel-label=Decide later"]
        for k, label in opts:
            argv += [k, label]
        picked = subprocess.run(argv, capture_output=True, text=True).stdout.strip()
        return picked if picked in dict(opts) else None
    notify(title, f"Run in a terminal: nodehop resolve {report['project']}")
    return None
