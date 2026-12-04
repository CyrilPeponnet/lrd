"""Capability tokens — what this instance can actually do.

A skill declares what it needs (`metadata.lrd-needs` in its SKILL.md); the
instance is probed for what it has. One vocabulary answers three questions:
can I run this skill, who can, and — once instances advertise their tokens —
who should I delegate to.

    cmd:kubectl          an executable on PATH
    env:KUBECONFIG       a non-empty environment variable
    net:prometheus:9090  a reachable host:port
    <anything else>      satisfied only if the operator declared it in
                         `daemon.capabilities`, e.g. `repo`, `gpu:cuda`

Unrecognized kinds fail closed: a skill needing `gpu:cuda` stays withheld
until someone says the instance has it. That is deliberate — declaring a
capability is one config line, while a skill that cannot work wastes a whole
run and lands a bad score on the harness rather than on the missing tool.
"""

import os
import shutil
import socket
import time
from collections.abc import Iterable

NET_TIMEOUT = 1.5

# Probing PATH and the network is cheap but not free, and a long-running
# daemon checks the same tokens on every task.
_CACHE_TTL = 300.0
_cache: dict[str, tuple[float, bool]] = {}


def _probe(token: str) -> bool:
    """Answer a probeable token by looking at the environment."""
    kind, _, value = token.partition(":")
    if kind == "cmd":
        return bool(value) and shutil.which(value) is not None
    if kind == "env":
        return bool(os.environ.get(value, "").strip())
    if kind == "net":
        host, _, port = value.rpartition(":")
        if not host or not port.isdigit():
            return False
        try:
            with socket.create_connection((host, int(port)), timeout=NET_TIMEOUT):
                return True
        except OSError:
            return False
    return False


def satisfied(token: str, declared: Iterable[str] = ()) -> bool:
    """Whether this instance has what `token` names.

    Args:
        token: A capability token.
        declared: Tokens the operator asserted in config, which are taken at
            their word — they cover what probing cannot see.

    Returns:
        True when the capability is present.
    """
    token = token.strip()
    if not token:
        return True
    if token in {t.strip() for t in declared}:
        return True
    if token.partition(":")[0] not in ("cmd", "env", "net"):
        return False  # only an operator can vouch for it

    now = time.monotonic()
    cached = _cache.get(token)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]
    result = _probe(token)
    _cache[token] = (now, result)
    return result


def unmet(needs: Iterable[str], declared: Iterable[str] = ()) -> list[str]:
    """The subset of `needs` this instance cannot satisfy, in order.

    Args:
        needs: Capability tokens a skill (or task) requires.
        declared: Operator-asserted tokens.

    Returns:
        Missing tokens — empty means good to go.
    """
    declared = {t.strip() for t in declared}
    return [token for token in needs if not satisfied(token, declared)]


def clear_cache() -> None:
    """Forget probe results (tests, and after installing something)."""
    _cache.clear()
