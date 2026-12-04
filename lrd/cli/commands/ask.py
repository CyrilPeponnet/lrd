"""`lrd ask`, `lrd answer`, `lrd note` — a task and the people around it.

The agent asks from inside a task and ends its turn; the task parks holding
no slot. A person answers, and the task resumes with the answer. A note is
context a person adds; the next attempt is given it.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING

from lrd.cli.registry import arg, command
from lrd.cli.ui import err, ok

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS


def _board(args: argparse.Namespace) -> BBS:
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent = load_agent(data_path / "agent.md")
    return BBS(data_path, agent.name, agent.fingerprint)


def next_message_id(task_id: str, taken: set[str]) -> str:
    """The task's own id the first time, then `<task>~2`, `<task>~3`, …"""
    candidate, n = task_id, 1
    while candidate in taken:
        n += 1
        candidate = f"{task_id}~{n}"
    return candidate


@command(
    "ask",
    help="Ask a person a question from inside a task, then end your turn",
    args=[
        arg("question", nargs="+", help="What you need to know"),
        arg("--options", help="Choices, comma-separated: answered with one of them"),
        arg("--to", default="", help="person:<name>; default the task's requester"),
    ],
)
def cmd_ask(args: argparse.Namespace) -> int:
    from lrd.cli._format import _split_list

    task_id = os.environ.get("LRD_TASK_ID", "")
    if not task_id:
        err("`lrd ask` is for a running task (LRD_TASK_ID is not set)")
        return 1
    bbs = _board(args)
    found = bbs.get_task(task_id)
    if not found.success or found.value is None:
        err(f"task {task_id} is not on this board")
        return 1
    task = found.value
    mid = next_message_id(task_id, set(task.exchanges) | set(task.asks))
    asked = bbs.ask(task_id, mid, " ".join(args.question), _split_list(args.options or ""), args.to)
    if not asked.success:
        err(asked.error or "could not ask")
        return 1
    ok(f"asked {mid}")
    print("End your turn now: the task waits, holding nothing, and resumes with the answer.")
    return 0


@command(
    "answer",
    help="Answer a question a task asked",
    args=[
        arg("message_id", help="The question's id (shown with it)"),
        arg("value", nargs="+", help="The answer"),
        arg("--as", dest="account", default="cli:local", help="Your linked account"),
    ],
)
def cmd_answer(args: argparse.Namespace) -> int:
    from lrd.federation import commands

    done = commands.answer(_board(args), args.account, args.message_id, " ".join(args.value))
    if not done.success:
        err(done.error or "could not answer")
        return 1
    ok(str(done.value))
    return 0


@command(
    "note",
    help="Add context to a task; its next attempt is given it",
    args=[
        arg("task_id", help="The task"),
        arg("text", nargs="+", help="The note"),
        arg("--as", dest="account", default="cli:local", help="Your linked account"),
    ],
)
def cmd_note(args: argparse.Namespace) -> int:
    from lrd.federation import commands

    done = commands.note(_board(args), args.account, args.task_id, " ".join(args.text))
    if not done.success:
        err(done.error or "could not add the note")
        return 1
    ok(str(done.value))
    return 0


@command(
    "inbox",
    help="Notifications for you: questions, approvals, results",
    args=[
        arg("--since", type=int, default=0, help="Only entries after this id"),
        arg("--as", dest="account", default="cli:local", help="Your linked account"),
        arg("--all", action="store_true", help="Include entries that do not interrupt"),
        arg("--json", action="store_true", help="Machine-readable output"),
    ],
)
def cmd_inbox(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from lrd.cli.ui import json_out, nothing
    from lrd.federation import commands, notify

    me = commands.whoami(args.data_path, args.account)
    if not me.success or me.value is None:
        err(me.error or "not linked")
        return 1
    notify.sync(args.data_path)
    entries = [
        e
        for e in notify.since(args.data_path, args.since, me.value.person_id)
        if args.all or e.kind in notify.INTERRUPTS
    ]
    if getattr(args, "json", False):
        return json_out([asdict(e) for e in entries])
    if not entries:
        return nothing("Nothing new.")
    for e in entries:
        choose = f"  [{' / '.join(e.options)}]" if e.options else ""
        answer = f"  → lrd answer {e.message_id} <value>" if e.key.startswith("ask:") else ""
        print(f"#{e.id} {e.kind}: {e.text}{choose}{answer}")
    return 0
