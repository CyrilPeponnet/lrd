"""The import hook: an instance's own say over peer work before it is queued.

Configured as `daemon.connectors.fleet.import_hook`, a command (argv string,
no shell). The daemon runs it for each new message it would import, after
every check that does not depend on the hook: the peer is verified and
trusted, the needs are met, the depth, deadline and meta are within limits.
The hook cannot grant trust, only shape or refuse what trust already let in.

stdin, one JSON object::

    {"from": "<peer id>", "fingerprint": "...", "trust": "trusted|delegated",
     "message": {"task_id", "goal", "context", "meta", "kind", "needs",
                 "intent", "depth", "deadline", "verifier", "priority"}}

stdout, one JSON object (empty stdout means accept unchanged)::

    {"action": "accept", "goal": "...", "context": "...", "executor": "..."}
    {"action": "refuse", "reason": "..."}

`goal`, `context` and `executor` are optional and replace the message's own.
A refusal is published to the sender as a decline with its reason. A hook
that fails (non-zero exit, a timeout, output that is not this shape) imports
nothing and refuses nothing: the message is offered again next cycle, and the
failure is reported, because a broken hook must not turn into a refusal the
sender acts on.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from typing import Any

#: The fields a hook may rewrite.
REWRITABLE = ("goal", "context", "executor")


@dataclass(frozen=True)
class HookVerdict:
    """What the hook decided: accept (possibly rewritten), refuse, or failed."""

    action: str  # accept | refuse | error
    goal: str | None = None
    context: str | None = None
    executor: str | None = None
    reason: str = ""


def run_hook(
    command: str, payload: dict[str, Any], timeout: float = 30.0, env: dict[str, str] | None = None
) -> HookVerdict:
    """Run the import hook on one message."""
    try:
        argv = shlex.split(command)
    except ValueError as error:
        return HookVerdict("error", reason=f"import_hook is not a valid command: {error}")
    if not argv:
        return HookVerdict("error", reason="import_hook is empty")
    try:
        done = subprocess.run(
            argv,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return HookVerdict("error", reason=f"import_hook timed out after {timeout:g}s")
    except OSError as error:
        return HookVerdict("error", reason=f"import_hook could not run: {error}")
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip()[-300:]
        return HookVerdict("error", reason=f"import_hook exited {done.returncode}: {tail}")
    return parse_verdict(done.stdout)


def parse_verdict(stdout: str) -> HookVerdict:
    """Read the hook's stdout; anything but the documented shape is an error."""
    if not stdout.strip():
        return HookVerdict("accept")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as error:
        return HookVerdict("error", reason=f"import_hook printed invalid JSON: {error}")
    if not isinstance(data, dict):
        return HookVerdict("error", reason="import_hook must print a JSON object")
    action = data.get("action", "accept")
    unknown = set(data) - {"action", "reason", *REWRITABLE}
    if unknown:
        return HookVerdict("error", reason=f"import_hook printed unknown keys: {sorted(unknown)}")
    if action == "refuse":
        reason = str(data.get("reason") or "").strip() or "refused by the import hook"
        return HookVerdict("refuse", reason=reason)
    if action != "accept":
        return HookVerdict(
            "error", reason=f"import_hook action must be accept or refuse: {action!r}"
        )
    fields: dict[str, str | None] = {}
    for name in REWRITABLE:
        value = data.get(name)
        if value is not None and not isinstance(value, str):
            return HookVerdict("error", reason=f"import_hook {name} must be a string")
        fields[name] = value
    if fields["goal"] is not None and not fields["goal"].strip():
        return HookVerdict("error", reason="import_hook returned an empty goal")
    return HookVerdict(
        "accept", goal=fields["goal"], context=fields["context"], executor=fields["executor"]
    )
