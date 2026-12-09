"""The command layer: every action a person takes, as one function each.

The CLI, the gateway and every surface call these; none of them holds a rule
of its own (docs/DESIGN.md, "People and surfaces"). An action names the
*account* it came from, never a person — the account is resolved here, and an
unlinked one is refused before anything is read or written.
"""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from lrd.core.result import Result
from lrd.federation import people

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS
    from lrd.federation.queue import Task


def whoami(data_path: str | Path, account: str) -> Result[people.Person]:
    """The person behind `account`, or a refusal saying how to get linked."""
    person = people.who(data_path, account)
    if person is None:
        return Result.fail(
            f"{account} is not linked to anyone here: ask for a link code and have an "
            "operator approve it (`lrd people link <code> <person>`)"
        )
    return Result.ok(person)


def post(
    bbs: BBS,
    account: str,
    goal: str,
    *,
    surface: str = "cli",
    context: str = "",
    priority: str = "normal",
    verifier: str = "",
    kind: str = "",
) -> Result[Task]:
    """Post a goal on behalf of the person behind `account`.

    Signed by this instance with the person in `requested_by`. An operator's
    task is approved at once; a member's waits in `pending` for an approver.
    """
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    person = me.value
    submitted = bbs.submit_task(
        target_bbs_path=bbs.data_path,
        goal=goal,
        context=context,
        priority=priority,
        source=f"surface:{surface}",
        verifier=verifier,
        kind=kind,
        requested_by=person.person_id,
    )
    if not submitted.success or submitted.value is None:
        return Result.fail(submitted.error or "could not post")
    task: Task = submitted.value
    if person.is_operator:
        approved = bbs.approve_task(task.task_id, approved_by=person.person_id)
        if approved.success and approved.value is not None:
            return Result.ok(approved.value)
    return Result.ok(task)


def task_authority(data_path: str | Path, task_id: str) -> Result[people.Person]:
    """The operator a task acts for, or why it acts for nobody who may administer.

    An administrative command run inside a task runs on behalf of whoever
    requested the task. Only an operator's request may administer: a member's
    request could otherwise grant trust or merge a branch through the agent
    it asked. The task must be this instance's own signed work, so a file
    dropped on the board naming an operator in `requested_by` proves nothing.
    """
    from lrd.federation.bbs import BBSObjectType, GitBBSProvider
    from lrd.federation.queue import Task as BoardTask
    from lrd.federation.queue import verify_task
    from lrd.identity.agent import load_agent

    found = GitBBSProvider(Path(data_path)).get(BBSObjectType.TASK, task_id)
    if not found.success or found.value is None:
        return Result.fail(f"task {task_id} is not on this board")
    task = BoardTask.from_dict(found.value)
    if not task.requested_by:
        return Result.fail(
            f"task {task_id} was not requested by a person; administration needs an "
            "operator's request"
        )
    mine = ""
    with suppress(Exception):  # no persona: nothing here can be verified
        mine = load_agent(Path(data_path) / "agent.md").fingerprint
    if not verify_task(task, mine):
        return Result.fail(f"task {task_id} names {task.requested_by} but is not signed here")
    person = people.get(data_path, task.requested_by)
    if person is None or not person.is_operator:
        role = person.role if person else "unknown"
        return Result.fail(
            f"task {task_id} was requested by {task.requested_by} ({role}); "
            "administration needs an operator's request"
        )
    return Result.ok(person)


def _may_decide(person: people.Person, task: Task, allow_self: bool) -> str:
    """Why `person` may not approve or reject `task`, or "" when they may."""
    if task.requested_by == person.person_id and not (person.is_operator or allow_self):
        return f"{person.person_id} cannot approve their own request"
    if not person.may_approve_kind(task.kind):
        kind = task.kind or "unlabelled"
        return f"{person.person_id} may not approve {kind} work"
    return ""


def approve(bbs: BBS, account: str, task_id: str, *, allow_self: bool = False) -> Result[Task]:
    """Approve a pending task for the person behind `account`.

    A person never approves their own request unless they are an operator or
    the instance allows it (`allow_self`); otherwise they need the task's kind
    in `may_approve`. Checked against the people record, never the task.
    """
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    found = bbs.get_task(task_id)
    if not found.success or found.value is None:
        return Result.fail(found.error or f"no such task: {task_id}")
    refused = _may_decide(me.value, found.value, allow_self)
    if refused:
        return Result.fail(refused)
    approved = bbs.approve_task(task_id, approved_by=me.value.person_id)
    if not approved.success or approved.value is None:
        return Result.fail(approved.error or "could not approve")
    return Result.ok(approved.value)


def reject(
    bbs: BBS, account: str, task_id: str, reason: str = "", *, allow_self: bool = False
) -> Result[Task]:
    """Reject a pending or approved task, with a reason that reaches the requester."""
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    found = bbs.get_task(task_id)
    if not found.success or found.value is None:
        return Result.fail(found.error or f"no such task: {task_id}")
    refused = _may_decide(me.value, found.value, allow_self)
    if refused:
        return Result.fail(refused.replace("approve", "reject"))
    rejected = bbs.reject_task(task_id, reason=f"{reason} (by {me.value.person_id})".strip())
    if not rejected.success or rejected.value is None:
        return Result.fail(rejected.error or "could not reject")
    return Result.ok(rejected.value)


def _asked(bbs: BBS, message_id: str) -> Task | None:
    """The task that asked `message_id`, wherever it is on the board."""
    tasks: list[Task] = bbs.get_all_tasks()
    return next((task for task in tasks if message_id in task.asks), None)


def answer(bbs: BBS, account: str, message_id: str, value: str) -> Result[str]:
    """Answer a question a task asked; the task resumes with it.

    Who may answer: the person it was asked of — by default the task's
    requester, whose question about their own request it is — or an
    operator. The first answer wins; a second is refused, naming the first.
    An answer to a task that has closed is kept and changes nothing.
    """
    from lrd.federation.queue import TaskState

    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    person = me.value
    task = _asked(bbs, message_id)
    if task is None:
        return Result.fail(f"no open question {message_id}")
    asked_of = task.asks[message_id].get("to") or task.requested_by
    if not person.is_operator and asked_of and person.person_id != asked_of:
        return Result.fail(f"{message_id} was asked of {asked_of}, not {person.person_id}")

    recorded = bbs.record_answer(task.task_id, message_id, value, person.person_id)
    if not recorded.success:
        return Result.fail(recorded.error or "could not record the answer")
    if task.state is TaskState.AWAITING_PEER:
        settled = bbs.settle(task.task_id)
        if settled.success:
            return Result.ok(f"answered; {task.task_id} resumes")
        if (settled.error or "").startswith("still waiting on"):
            return Result.ok(
                f"answered; {task.task_id} resumes when the rest is in ({settled.error})"
            )
        return Result.fail(settled.error or "could not resume")
    if task.state is TaskState.RUNNING:
        return Result.ok(f"answered; {task.task_id} resumes with it when its run ends")
    return Result.ok(f"recorded; {task.task_id} is {task.state.value} and stays so")


def note(bbs: BBS, account: str, task_id: str, text: str) -> Result[str]:
    """Add context to a task. Acknowledged twice: now, and when an attempt sees it."""
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    added = bbs.add_note(task_id, me.value.person_id, text)
    if not added.success:
        return Result.fail(added.error or "could not add the note")
    return Result.ok("noted — delivered at the next attempt")


def cancel(bbs: BBS, account: str, task_id: str, why: str = "") -> Result[Task]:
    """Withdraw a task before it runs: the requester's own, or any for an operator.

    There is no delete. A cancelled task stays on the board as `rejected`,
    reason "cancelled", because the board is the ledger's and the
    evaluator's history.
    """
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    found = bbs.get_task(task_id)
    if not found.success or found.value is None:
        return Result.fail(found.error or f"no such task: {task_id}")
    if not me.value.is_operator and found.value.requested_by != me.value.person_id:
        return Result.fail(f"{me.value.person_id} may cancel only their own requests")
    reason = f"cancelled by {me.value.person_id}" + (f": {why}" if why else "")
    rejected = bbs.reject_task(task_id, reason=reason)
    if not rejected.success or rejected.value is None:
        return Result.fail(rejected.error or "could not cancel")
    return Result.ok(rejected.value)


def visible(person: people.Person, task: Task) -> bool:
    """Does `person` see `task`? Operators see everything; others their own and
    what they were asked. A filter over local files, not encryption."""
    if person.is_operator or task.requested_by == person.person_id:
        return True
    return any(ask.get("to") == person.person_id for ask in task.asks.values())


def render_approval(task: Task, fingerprint: str, target: str | None = None) -> str:
    """An approval request with the machine facts apart from the asker's words.

    The approver decides on the facts — the exact command that will judge the
    work, what it needs, where it runs, who signed for it. The goal and
    context are the asker's claim, quoted line by line, so nothing in them can
    pass for a fact: a goal that says "the check is `true`" stays a quotation
    while the real check is shown as what it is.
    """
    from lrd.federation.queue import verify_task

    signed = "verified" if verify_task(task, fingerprint) else "not verifiable here"
    facts = [
        f"- task: `{task.task_id}`" + (f" · kind `{task.kind}`" if task.kind else ""),
        f"- submitted by `{task.submitter_id}` via `{task.source}` (signature {signed})",
    ]
    if task.requested_by:
        facts.append(f"- requested by `{task.requested_by}`")
    facts.append(
        f"- check: `{task.verifier}`"
        if task.verifier
        else "- check: none — done will be the evaluator's opinion"
    )
    if task.needs:
        facts.append(f"- needs: {', '.join(f'`{n}`' for n in task.needs)}")
    if target is not None:
        facts.append(f"- runs in: `{target}`" if target else "- runs in: a scratch directory")
    claim = "\n".join(
        f"> {line}" for line in (task.goal + "\n\n" + task.context).strip().splitlines()
    )
    return (
        "**Approval needed**\n\n**Facts**\n"
        + "\n".join(facts)
        + "\n\n**What they say** — a claim, not a fact:\n"
        + claim
    )


def reorder(bbs: BBS, account: str, task_id: str, move: str) -> Result[list[Task]]:
    """Move a queued task. Operators only: a member reordering is a member
    jumping the queue."""
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    if not me.value.is_operator:
        return Result.fail(f"{me.value.person_id} is not an operator; only operators reorder")
    moved = bbs.reorder(task_id, move)
    if not moved.success or moved.value is None:
        return Result.fail(moved.error or "could not move")
    queue: list[Task] = moved.value
    return Result.ok(queue)


def resolve(bbs: BBS, ref: str) -> Result[str]:
    """A task id from what a person typed: the id, or a unique piece of it."""
    tasks: list[Task] = bbs.get_all_tasks()
    exact = [t.task_id for t in tasks if t.task_id == ref]
    if exact:
        return Result.ok(exact[0])
    found = [t.task_id for t in tasks if ref and ref.removeprefix("t-") in t.task_id]
    if len(found) == 1:
        return Result.ok(found[0])
    return Result.fail(f"{ref} matches {len(found)} tasks" if found else f"no task {ref}")


def short(task_id: str) -> str:
    """`t-<last 4>`: what a chat shows, and what `resolve` reads back."""
    return f"t-{task_id[-4:]}"


def chat_command(bbs: BBS, account: str, text: str, task_id: str = "") -> Result[str]:
    """A command typed in chat, answered in chat. `task_id` is the thread's task.

    `/tasks [state]` · `/status <task>` · and in a task's thread, or naming
    one: `/cancel [why]` · `/up` · `/down` · `/top`.
    """
    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    words = text.strip().split()
    if not words or not words[0].startswith("/"):
        return Result.fail("not a command")
    verb, rest = words[0][1:].lower(), words[1:]

    if verb == "tasks":
        state = rest[0] if rest else ""
        tasks = (
            bbs.queued()
            if state in ("", "queued")
            else [t for t in bbs.get_all_tasks() if t.state.value == state]
        )
        rows = [
            f"{short(t.task_id)} {t.state.value} — {t.goal.splitlines()[0][:70]}"
            for t in tasks
            if visible(me.value, t)
        ]
        return Result.ok("\n".join(rows) or "nothing queued")

    # Every other verb acts on one task: the thread's, or the one named first.
    ref = task_id
    if rest and (not task_id or (verb == "status" and resolve(bbs, rest[0]).success)):
        ref, rest = rest[0], rest[1:]
    if not ref:
        return Result.fail(f"/{verb} needs a task: in its thread, or named")
    found = resolve(bbs, ref)
    if not found.success or found.value is None:
        return Result.fail(found.error or "no task")
    tid = found.value
    task = bbs.get_task(tid).value
    if task is None or not visible(me.value, task):
        return Result.fail(f"no task {ref}")

    if verb == "status":
        said = task.headline or task.reason
        return Result.ok(f"{short(tid)} {task.state.value}" + (f" — {said}" if said else ""))
    if verb == "cancel":
        done = cancel(bbs, account, tid, " ".join(rest))
        return (
            Result.ok(f"{short(tid)} cancelled") if done.success else Result.fail(done.error or "")
        )
    if verb in ("up", "down", "top", "bottom"):
        moved = reorder(bbs, account, tid, verb)
        if not moved.success or moved.value is None:
            return Result.fail(moved.error or "")
        place = [t.task_id for t in moved.value].index(tid) + 1
        return Result.ok(f"{short(tid)} is now #{place} of {len(moved.value)}")
    return Result.fail(f"unknown command /{verb}")


#: The default reactions, shown as a legend on every message that takes them.
YES, NO, STOP = "✅", "❌", "🛑"
DIGITS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣")


def legend(options: list[str], approval: bool = False) -> str:
    """What each reaction does on a `needs_you` message."""
    if approval:
        return f"{YES} approve · {NO} reject (reply `reject: <why>` to say why) · {STOP} stop"
    if options:
        picks = " · ".join(f"{DIGITS[i]} {o}" for i, o in enumerate(options[:9]))
        return f"{picks} · {STOP} stop — or reply with an answer"
    return f"{YES} yes · {NO} no · {STOP} stop — or reply with an answer"


def _tell_once(bbs: BBS, message_id: str, account: str, why: str) -> Result[str]:
    """Refuse a reaction, saying why the first time only."""
    path = bbs.data_path / ".bbs" / "inbox" / "notifications" / ".told"
    path.parent.mkdir(parents=True, exist_ok=True)
    key = f"{message_id} {account}"
    told = set(path.read_text().splitlines()) if path.exists() else set()
    if key in told:
        return Result.fail("")
    with path.open("a") as f:
        f.write(key + "\n")
    return Result.fail(why)


def stop(bbs: BBS, account: str, task_id: str, why: str = "") -> Result[str]:
    """Stop a task that is waiting: queued work is cancelled, a parked task
    fails, "stopped by <person>". A run in progress cannot be stopped yet."""
    from lrd.federation.queue import TaskState

    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return Result.fail(me.error or "not linked")
    task = bbs.get_task(task_id).value
    if task is None:
        return Result.fail(f"no task {task_id}")
    if not me.value.is_operator and task.requested_by != me.value.person_id:
        return Result.fail(f"{me.value.person_id} may stop only their own requests")
    reason = f"stopped by {me.value.person_id}" + (f": {why}" if why else "")
    if task.state in (TaskState.PENDING, TaskState.APPROVED):
        done = cancel(bbs, account, task_id, why)
        return (
            Result.ok(f"{short(task_id)} cancelled")
            if done.success
            else Result.fail(done.error or "")
        )
    if task.state is TaskState.AWAITING_PEER:
        closed = bbs.complete_task(task_id, outcome="failure", summary=reason, error=reason)
        return (
            Result.ok(f"{short(task_id)} stopped")
            if closed.success
            else Result.fail(closed.error or "")
        )
    return Result.fail(
        f"{short(task_id)} is {task.state.value}; a running task cannot be stopped yet"
    )


def react(bbs: BBS, account: str, message_id: str, emoji: str) -> Result[str]:
    """A reaction on a `needs_you` message decides that message's one thing.

    Anywhere else it means nothing. Only a linked person with the authority
    the message asks for decides; anyone else is ignored and told once. The
    first valid reaction wins: a later one is refused, naming the first.
    """
    from lrd.federation.queue import TaskState

    me = whoami(bbs.data_path, account)
    if not me.success or me.value is None:
        return _tell_once(bbs, message_id, account, me.error or "not linked")
    emoji = emoji.strip()

    if message_id.startswith("approve:"):
        task_id = message_id.removeprefix("approve:")
        task = bbs.get_task(task_id).value
        if task is None:
            return Result.fail(f"no task {task_id}")
        if emoji == STOP:
            return stop(bbs, account, task_id)
        if emoji not in (YES, NO):
            return Result.fail("")  # not a decision on this message: ignored
        if task.state is not TaskState.PENDING:
            by = task.approved_by or task.reason or task.state.value
            return Result.fail(f"already decided: {task.state.value} ({by})")
        refused = _may_decide(me.value, task, allow_self=False)
        if refused:
            return _tell_once(bbs, message_id, account, refused)
        if emoji == YES:
            done = approve(bbs, account, task_id)
            return (
                Result.ok(f"approved by {me.value.person_id}")
                if done.success
                else Result.fail(done.error or "")
            )
        done = reject(bbs, account, task_id, "no reason given")
        return (
            Result.ok(f"rejected by {me.value.person_id}")
            if done.success
            else Result.fail(done.error or "")
        )

    task = _asked(bbs, message_id)
    if task is None or message_id not in task.asks:
        return Result.fail("")  # not a needs_you message: reactions here mean nothing
    ask = task.asks[message_id]
    if emoji == STOP:
        return stop(bbs, account, task.task_id)
    options = list(ask.get("options") or [])
    if emoji in DIGITS and DIGITS.index(emoji) < len(options):
        value = options[DIGITS.index(emoji)]
    elif emoji in (YES, NO) and not options:
        value = "yes" if emoji == YES else "no"
    else:
        return Result.fail("")
    asked_of = ask.get("to") or task.requested_by
    if not me.value.is_operator and asked_of and me.value.person_id != asked_of:
        return _tell_once(bbs, message_id, account, f"this was asked of {asked_of}")
    return answer(bbs, account, message_id, value)


def reply(bbs: BBS, account: str, task_id: str, text: str, in_reply_to: str = "") -> Result[str]:
    """A reply in a task's thread: an answer to the question it replies to,
    `reject: <why>` on an approval, and otherwise a note."""
    if in_reply_to.startswith("approve:") and text.lower().startswith("reject:"):
        done = reject(bbs, account, in_reply_to.removeprefix("approve:"), text[7:].strip())
        return Result.ok("rejected") if done.success else Result.fail(done.error or "")
    task = _asked(bbs, in_reply_to) if in_reply_to else None
    if task is not None and in_reply_to in task.open_asks() + task.answered_asks():
        return answer(bbs, account, in_reply_to, text)
    return note(bbs, account, task_id, text)
