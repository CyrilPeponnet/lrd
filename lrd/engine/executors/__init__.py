"""Executor registry and factory.

This module provides the registry of available executors and a factory
function to instantiate them by name.

New executors can be added to the EXECUTORS dict to make them available.
"""

from typing import Any

from lrd.engine.base import Executor
from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from lrd.engine.executors.command import CommandExecutor
from lrd.engine.executors.pi import PiExecutor

# Registry of available executors.
# Provider affinity (per-instance config, not runtime logic):
#   Anthropic models -> claude_code (harness tuned for Claude)
#   everything else / multi-provider / local -> pi (--provider/--model)
#   any other CLI -> command, described entirely in config (no code)
EXECUTORS: dict[str, type[Executor]] = {
    "claude_code": ClaudeCodeExecutor,
    "pi": PiExecutor,
    "command": CommandExecutor,
}


def get_executor(name: str, **config: Any) -> Executor:
    """Get an executor by name.

    Args:
        name: Executor name (must be in EXECUTORS registry)
        **config: Configuration options passed to executor constructor

    Returns:
        Instantiated executor

    Raises:
        ValueError: If executor name is not found
    """
    if name not in EXECUTORS:
        available = ", ".join(EXECUTORS.keys())
        raise ValueError(f"Unknown executor: {name}. Available: {available}")
    return EXECUTORS[name](**config)


def list_executors() -> list[str]:
    """List available executor names."""
    return list(EXECUTORS.keys())


__all__ = [
    "EXECUTORS",
    "get_executor",
    "list_executors",
    "ClaudeCodeExecutor",
    "PiExecutor",
    "CommandExecutor",
]
