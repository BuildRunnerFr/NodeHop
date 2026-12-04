"""Task modules: each one knows how to stop, snapshot and resume one kind of work."""

from __future__ import annotations

from typing import Dict, Type

from nodehop.modules.base import Module
from nodehop.modules.claude_code import ClaudeCodeModule
from nodehop.modules.codex import CodexModule
from nodehop.modules.command import CommandModule

MODULES: Dict[str, Type[Module]] = {
    ClaudeCodeModule.name: ClaudeCodeModule,
    CodexModule.name: CodexModule,
    CommandModule.name: CommandModule,
}


def get_module(name: str) -> Type[Module]:
    if name not in MODULES:
        raise KeyError(f"unknown module '{name}' (available: {', '.join(sorted(MODULES))})")
    return MODULES[name]


# `nodehop on --agent <name>`: friendly names for the modules that run an agent.
AGENTS = {"claude": "claude-code", "claude-code": "claude-code", "codex": "codex"}
