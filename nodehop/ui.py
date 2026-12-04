"""Small terminal UI for the setup wizard: arrow-key menus, prompts with defaults.

Standard library only. Falls back to numbered choices when the terminal does
not support raw key reading (or stdin is not a terminal).
"""

from __future__ import annotations

import os
import sys
from typing import List, Optional, Sequence

try:  # POSIX only; the fallback covers the rest
    import termios
    import tty
except ImportError:  # pragma: no cover
    termios = None  # type: ignore
    tty = None  # type: ignore


def _color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"


def style(text: str, *codes: str) -> str:
    if not _color():
        return text
    table = {"bold": "1", "dim": "2", "green": "32", "yellow": "33", "red": "31", "cyan": "36", "magenta": "35"}
    return "".join(f"\033[{table[c]}m" for c in codes) + text + "\033[0m"


def title(text: str) -> None:
    print()
    print(style(f"  {text}", "bold", "magenta"))
    print(style("  " + "─" * len(text), "dim"))


def step(text: str) -> None:
    print(style("  ▸ ", "cyan") + text)


def ok(text: str) -> None:
    print(style("  ✓ ", "green") + text)


def warn(text: str) -> None:
    print(style("  ! ", "yellow") + text)


def fail(text: str) -> None:
    print(style("  ✗ ", "red") + text)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def ask(question: str, default: Optional[str] = None) -> str:
    hint = style(f" [{default}]", "dim") if default else ""
    while True:
        answer = input(style("  ? ", "cyan") + style(question, "bold") + hint + " ").strip()
        if answer:
            return answer
        if default is not None:
            return default


def _read_key() -> str:
    fd = sys.stdin.fileno()
    ch = os.read(fd, 1).decode(errors="ignore")
    if ch == "\x1b":
        seq = os.read(fd, 2).decode(errors="ignore")
        return {"[A": "up", "[B": "down"}.get(seq, "")
    if ch in ("\r", "\n"):
        return "enter"
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch in ("k", "j"):
        return "up" if ch == "k" else "down"
    return ch


def select(question: str, options: Sequence[str], hints: Optional[Sequence[str]] = None, default: int = 0) -> int:
    """Let the user pick one option; returns its index."""
    hints = list(hints or [""] * len(options))
    print(style("  ? ", "cyan") + style(question, "bold") + style("  (↑/↓, Enter)", "dim"))
    if termios is None or not interactive():
        return _select_numbered(options, hints, default)
    fd = sys.stdin.fileno()
    try:
        saved = termios.tcgetattr(fd)
    except termios.error:
        return _select_numbered(options, hints, default)
    current = default

    def draw(first: bool) -> None:
        if not first:
            sys.stdout.write(f"\033[{len(options)}A")
        for i, (opt, hint) in enumerate(zip(options, hints)):
            mark = style("❯ ", "cyan") if i == current else "  "
            label = style(opt, "bold", "cyan") if i == current else opt
            extra = style(f"  {hint}", "dim") if hint else ""
            sys.stdout.write(f"\r\033[2K    {mark}{label}{extra}\n")
        sys.stdout.flush()

    draw(True)
    try:
        tty.setcbreak(fd)
        while True:
            key = _read_key()
            if key == "up":
                current = (current - 1) % len(options)
            elif key == "down":
                current = (current + 1) % len(options)
            elif key == "enter":
                break
            elif key.isdigit() and 1 <= int(key) <= len(options):
                current = int(key) - 1
            else:
                continue
            draw(False)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return current


def _select_numbered(options: Sequence[str], hints: List[str], default: int) -> int:
    for i, (opt, hint) in enumerate(zip(options, hints), 1):
        extra = f"  ({hint})" if hint else ""
        print(f"    {i}. {opt}{extra}")
    while True:
        raw = input(f"    choice [{default + 1}]: ").strip()
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw) - 1


def confirm(question: str, default: bool = True) -> bool:
    return select(question, ["Yes", "No"], default=0 if default else 1) == 0
