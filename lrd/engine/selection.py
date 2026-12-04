"""Choosing which executor runs a task.

Precedence, highest first:

1. **explicit** — the task named one (``lrd bbs submit --executor deep``)
2. **policy** — ``detect`` reads the managed repo's conventions,
   ``llm`` asks a model to pick from the profiles' descriptions
3. **default** — the pool's default profile

The daemon owns the async LLM call; this module owns the knowledge about
profiles and conventions, so both stay testable on their own.
"""

import re
from pathlib import Path

from lrd.engine.pool import ExecutorPool

# Which adapter a repository's own convention file implies. An executor
# that reads a repo's instructions natively does better work in it.
CONVENTION_FILES: dict[str, str] = {
    "CLAUDE.md": "claude_code",
    ".claude/CLAUDE.md": "claude_code",
    "AGENTS.md": "pi",
}

POLICIES = ("default", "detect", "llm")


def detect_profile(repo: str | Path, pool: ExecutorPool) -> str | None:
    """The profile whose adapter matches the repo's convention files.

    Args:
        repo: Managed repository (empty/missing → no signal).
        pool: Available profiles.

    Returns:
        A profile name, or None when nothing matches.
    """
    if not repo:
        return None
    root = Path(repo).expanduser()
    if not root.is_dir():
        return None

    for filename, adapter in CONVENTION_FILES.items():
        if not (root / filename).exists():
            continue
        for name, profile_adapter in pool.adapters().items():
            if profile_adapter == adapter:
                return name
    return None


def build_selection_prompt(goal: str, pool: ExecutorPool, context: str = "") -> str:
    """The prompt asking a model to pick a profile for this goal.

    The context matters as much as the goal. Work delegated by a peer arrives
    carrying why that peer could not do it — and when the reason is the model
    that ran it, picking the cheapest profile here reproduces the failure on a
    different machine. An instance that serves models for others is only
    useful if it can act on that.
    """
    from lrd.templates import load_prompt

    return load_prompt(
        "executor_selection",
        goal=goal[:2000],
        profiles=pool.describe(),
        context=(context or "").strip()[:1500] or "(none)",
    )


def parse_selection(text: str, pool: ExecutorPool) -> str | None:
    """The profile name from a selection response, or None if unusable.

    The menu is rendered as ``- hosted: claude_code (sonnet) — description``,
    and a model asked for "the name" sometimes answers with the line rather
    than the name. That was read as no choice at all, and the caller fell back
    to the default profile — silently, and in the one case that matters most:
    work delegated *because* the sender's model would not do it, handed to the
    default, which on a fleet of similar instances is another model of the
    same family. The reasoning was sound and discarded on a formatting detail.

    So a leading name followed by a separator is accepted. Anything that does
    not resolve to exactly one known profile is still refused — a tolerant
    parser that guesses is worse than one that abstains.
    """
    from lrd.core.utils import extract_json

    data = extract_json(text or "")
    if not data:
        return None
    choice = str(data.get("executor", "")).strip()
    if choice in pool:
        return choice
    head = re.split(r"[\s:(,—–-]", choice, maxsplit=1)[0].strip()
    return head if head and head in pool else None
