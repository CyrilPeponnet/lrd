"""The task queue: what work has been asked for, and how far along it is.

Split from `bbs.py`, which had grown to hold three unrelated things — a storage
provider, an identity and trust register, and this. The queue is the part with
a lifecycle (pending → approved → running → completed) and the part every other
subsystem touches, so it is worth reading on its own.

Trust is not here. The queue asks two questions of it — may this submitter's
work be auto-approved, and who vouched for this task — and both arrive as
callables from the board. The queue never reaches back into the register, which
is what keeps "who may ask" and "what was asked" separable.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from lrd.core.result import Result
from lrd.engine.base import headline_from


def new_task_id(goal: str) -> str:
    """A task id that is sortable, recognisable, and actually unique.

    It was the timestamp to the second plus eight bytes of the goal hash,
    which meant two identical goals submitted in the same second produced the
    *same* id — and the second one silently overwrote the first, because the
    board is a key-value store and neither call had any reason to fail. A
    connector retrying, a cron firing twice, a loop filing the same repair:
    all of them lost work without an error anywhere.

    The timestamp stays because a board sorts by id, and the goal hash stays
    because it groups the same goal at a glance. The random tail is what
    makes the id an identifier rather than a description.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"task-{stamp}-{hashlib.sha256(goal.encode()).hexdigest()[:8]}-{secrets.token_hex(4)}"


class BBSObjectType(Enum):
    """Types of objects on the bulletin board."""

    BOTCARD = "botcard"  # Agent identity/capabilities
    TASK = "task"  # Work request
    RESULT = "result"  # Task outcome
    APPROVAL = "approval"  # Trust or task approval
    MESSAGE = "message"  # General communication


class TaskState(Enum):
    """Task lifecycle states."""

    PENDING = "pending"  # Submitted, awaiting approval
    APPROVED = "approved"  # Approved, ready for execution
    RUNNING = "running"  # Currently executing
    # Handed to a peer and waiting for its answer. Parked rather than running,
    # so it holds no execution slot; parked rather than completed, because the
    # deliverable usually still has to be produced here once the answer lands.
    # Every selector filters on the state field, so nothing claims it.
    AWAITING_PEER = "awaiting_peer"
    COMPLETED = "completed"  # Done successfully
    FAILED = "failed"  # Done with error
    REJECTED = "rejected"  # Not approved


@dataclass
class Task:
    """A work request submitted to an agent's board."""

    task_id: str  # Unique task identifier
    submitter_id: str  # Agent ID of requester
    submitter_fingerprint: str  # For verification
    goal: str  # What to do
    context: str = ""  # Additional context
    priority: str = "normal"  # low, normal, high, critical
    source: str = "agent"  # Origin: "agent", "webhook", "matrix", "cron"
    verifier: str = ""  # Optional gate command (tests, lint, check script)
    # What sort of work this is — "deploy", "triage", "refactor". Declared by
    # the submitter, never inferred: replay aggregates delivery rates per kind
    # so a policy can learn "this profile is good at *that*", and a label
    # guessed from the goal text buckets every goal on its own, which is the
    # one-sample-per-episode problem it exists to fix.
    kind: str = ""
    executor: str = ""  # Executor profile to use; empty = let the policy choose
    compete: list[str] = field(default_factory=list)  # Profiles to race; judge elects
    # Capability tokens the work requires (core.capability): cmd:, env:, net:,
    # or declared. An instance that cannot satisfy them is not the right place
    # to run this — the same check a recipient already applies before accepting
    # a peer's work, now available before the work is dispatched at all.
    needs: list[str] = field(default_factory=list)
    # The answer a peer returned for this work, set when the task is resumed.
    # It carries the answer into the retry *and* marks the task as already
    # resumed, so a second result cannot restart it in a loop.
    peer_result: str = ""
    # Who really asked, provably. `submitter_id` and `submitter_fingerprint`
    # are self-asserted and both are published in the agent's card, so on their
    # own they prove only that the writer read a public file. The signature
    # covers the fields below that say what was asked for; the key is carried
    # so a recipient can bind it to the fingerprint it already trusts, exactly
    # as `Fleet._check_card` does for a card.
    submitter_public_key: str = ""
    signature: str = ""
    state: TaskState = TaskState.PENDING
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    approved_at: str | None = None
    approved_by: str | None = None  # "human" or agent_id
    started_at: str | None = None
    completed_at: str | None = None
    result_id: str | None = None  # Link to result object
    # What came of it, in one line — copied from the result when the task
    # closes. Denormalised on purpose: every listing and the board read tasks
    # and not results, and a row that says only what was *asked* leaves the
    # reader to open each one to find out what happened.
    headline: str = ""
    # Why it ended the way it did, when a person or a rule ended it: the
    # rejection's reason. Lifecycle, not request — outside `SIGNED_FIELDS`.
    reason: str = ""
    # Answers this task was resumed with, by exchange (message) id, each the
    # first answer that arrived. One resume per exchange: a second answer to
    # the same message is refused, naming this one.
    exchanges: dict[str, str] = field(default_factory=dict)
    # The executor session a parked run left, when its adapter can resume it:
    # the answer is handed to that session instead of to a fresh run.
    session: str = ""
    # The person a surface posted this for (`person:<name>`), when one did.
    # Signed: a task file cannot claim a requester it was not posted by.
    requested_by: str = ""
    # Questions the run asked a person, by message id: {to, question,
    # options, asked_at, and once answered: answer, answered_by}. An ask is
    # open until its id is in `exchanges` (delivered) or it holds an answer.
    asks: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Context people added: [{id, by, text, at, delivered}], `delivered`
    # being the attempt that saw it, 0 until one has. Outside the signature.
    notes: list[dict[str, Any]] = field(default_factory=list)
    # The board's order, where an operator set one: lower runs first. It is
    # the board's, like `state`, not the request's — outside the signature.
    order: float | None = None
    # Where peer work came from, as the sender gave it (str -> str). Signed when set.
    meta: dict[str, str] = field(default_factory=dict)
    # Delegation hops behind this task: 0 when asked here, n when imported at hop n.
    depth: int = 0
    # Peers' answers by exchange id, awaiting the join: {peer, status, text, question, at}.
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Fleet asks sent for this task: the join waits on these and on `asks` together.
    fleet_asks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": BBSObjectType.TASK.value,
            "task_id": self.task_id,
            "submitter_id": self.submitter_id,
            "submitter_fingerprint": self.submitter_fingerprint,
            "goal": self.goal,
            "context": self.context,
            "priority": self.priority,
            "source": self.source,
            "verifier": self.verifier,
            "kind": self.kind,
            # Persisted because the daemon reads every task back from the board
            # before it runs: dropping this here left `task.needs` empty by the
            # time anything looked, so `--needs` was documented and inert and
            # the capability route to a peer never fired for queued work.
            "needs": self.needs,
            "peer_result": self.peer_result,
            "submitter_public_key": self.submitter_public_key,
            "signature": self.signature,
            "executor": self.executor,
            "compete": self.compete,
            "state": self.state.value,
            "created_at": self.created_at,
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "result_id": self.result_id,
            "headline": self.headline,
            "session": self.session,
            "reason": self.reason,
            "exchanges": self.exchanges,
            "requested_by": self.requested_by,
            "asks": self.asks,
            "notes": self.notes,
            "order": self.order,
            "meta": self.meta,
            "depth": self.depth,
            "answers": self.answers,
            "fleet_asks": self.fleet_asks,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        return cls(
            task_id=data["task_id"],
            submitter_id=data["submitter_id"],
            submitter_fingerprint=data["submitter_fingerprint"],
            goal=data["goal"],
            context=data.get("context", ""),
            priority=data.get("priority", "normal"),
            source=data.get("source", "agent"),
            verifier=data.get("verifier", ""),
            kind=data.get("kind", ""),
            needs=list(data.get("needs") or []),
            peer_result=data.get("peer_result", ""),
            submitter_public_key=data.get("submitter_public_key", ""),
            signature=data.get("signature", ""),
            executor=data.get("executor", ""),
            compete=list(data.get("compete") or []),
            state=TaskState(data.get("state", "pending")),
            created_at=data.get("created_at", datetime.now(UTC).isoformat()),
            approved_at=data.get("approved_at"),
            approved_by=data.get("approved_by"),
            started_at=data.get("started_at"),
            completed_at=data.get("completed_at"),
            result_id=data.get("result_id"),
            headline=data.get("headline", ""),
            session=data.get("session", ""),
            reason=data.get("reason", ""),
            exchanges=dict(data.get("exchanges") or {}),
            requested_by=data.get("requested_by", ""),
            asks=dict(data.get("asks") or {}),
            notes=list(data.get("notes") or []),
            order=data.get("order"),
            meta={str(k): str(v) for k, v in (data.get("meta") or {}).items()},
            depth=int(data.get("depth") or 0),
            answers=dict(data.get("answers") or {}),
            fleet_asks=[str(m) for m in data.get("fleet_asks") or []],
        )

    def open_asks(self) -> list[str]:
        """Questions still waiting for anyone: asked, not answered."""
        return [
            mid
            for mid, ask in self.asks.items()
            if mid not in self.exchanges and not ask.get("answer")
        ]

    def answered_asks(self) -> list[str]:
        """Questions answered while the run that asked was still going."""
        return [
            mid for mid, ask in self.asks.items() if mid not in self.exchanges and ask.get("answer")
        ]

    def unseen_notes(self) -> list[dict[str, Any]]:
        return [n for n in self.notes if not n.get("delivered")]


#: What a submitter attests to: what was asked for, never what happened to it.
#: The lifecycle is excluded on purpose — a signature over `state` would be
#: void the moment the task moved from `pending` to `approved`, and the
#: recipient owns the lifecycle anyway. The submitter owns the request.
#: Work whose claim is demonstrated rather than averaged. A **defect** is
#: something broken — "this failure stops happening". A **gap** is something
#: absent — "this becomes possible". They read differently and they are the
#: same experiment: a command that fails now and passes when the work is
#: done. Only a claim about an *average* needs the evolution canary, and
#: most changes worth making are not that.
#:
#: `investigate` is deliberately not here, and the omission is the point: an
#: investigation produces a finding rather than a change, so there is nothing
#: to demonstrate and nothing to gate. What bounds it instead is a budget —
#: `max_open_investigations` — because a verdict that costs nothing to file
#: is the one a judge will reach for every time if it is allowed to.
REPRODUCED_KINDS = ("defect", "gap")

SIGNED_FIELDS = (
    "task_id",
    "submitter_id",
    "goal",
    "context",
    "priority",
    "source",
    "verifier",
    "kind",
    "needs",
    "created_at",
    # Signed only when set, so tasks signed before it existed still verify —
    # and a requester added to a task that had none voids its signature.
    "requested_by",
    "meta",
    "depth",
)

#: Fields signed only when set, so a signature made before they existed still verifies.
_SIGNED_WHEN_SET = ("requested_by", "meta", "depth")


def signing_payload(task: Task) -> bytes:
    """The exact bytes a submitter signs, canonically ordered.

    Sorted keys and no incidental whitespace, so the same request produces the
    same bytes on both sides of the wire regardless of how it was serialised.
    """
    return json.dumps(
        {
            name: getattr(task, name)
            for name in SIGNED_FIELDS
            if name not in _SIGNED_WHEN_SET or getattr(task, name)
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def sign_task(task: Task, key_path: Path, public_key: str) -> bool:
    """Attest to this request with `key_path`. True when it was signed.

    Signing is best effort: an instance with no key still queues work, it just
    cannot have it auto-approved. That is the right failure — unsigned work
    waits for a human rather than being rejected.
    """
    from lrd.identity.signing import sign_data

    try:
        signature = sign_data(signing_payload(task), key_path)
    except Exception:
        return False
    if not signature:
        return False
    task.signature = signature.decode() if isinstance(signature, bytes) else str(signature)
    task.submitter_public_key = public_key
    return True


def verify_task(task: Task, trusted_fingerprint: str) -> bool:
    """Whether this request really came from the holder of `trusted_fingerprint`.

    Two things have to hold, for the same reason `Peer.verified` needs both: the
    signature must check out against the key the task carries, and that key must
    be the one already trusted. A valid signature by an unknown key proves only
    that somebody owns *a* key.
    """
    from lrd.identity.signing import fingerprint_of_public_key, verify_signature

    key, signature = task.submitter_public_key, task.signature
    if not (key and signature and trusted_fingerprint):
        return False
    try:
        if fingerprint_of_public_key(key) != trusted_fingerprint:
            return False
        return bool(verify_signature(signing_payload(task), signature.encode(), key))
    except Exception:
        return False


@dataclass
class TaskResult:
    """Outcome of a completed task."""

    result_id: str
    task_id: str  # Link back to task
    executor_id: str  # Agent that ran it
    outcome: str  # success, failure, partial
    summary: str  # Human-readable summary — the executor's closing message
    # One line for a listing, from the executor's `LRD-HEADLINE:`. A field
    # rather than a metadata key because every listing reads it.
    headline: str = ""
    output: str = ""  # Full output (may be truncated)
    error: str | None = None  # Error message if failed
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    executor: str = ""  # Executor adapter that did the work, e.g. "ClaudeCode(sonnet)"
    # Gate record and other executor-side facts (verifier command, attempts,
    # usage) that would otherwise be dropped when the result hits the board —
    # without them nobody can audit how a task passed or failed.
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": BBSObjectType.RESULT.value,
            "result_id": self.result_id,
            "task_id": self.task_id,
            "executor_id": self.executor_id,
            "executor": self.executor,
            "outcome": self.outcome,
            "summary": self.summary,
            "headline": self.headline,
            "output": self.output,
            "error": self.error,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskResult:
        return cls(
            result_id=data["result_id"],
            task_id=data["task_id"],
            executor_id=data["executor_id"],
            outcome=data["outcome"],
            summary=data["summary"],
            headline=data.get("headline", ""),
            output=data.get("output", ""),
            error=data.get("error"),
            created_at=data.get("created_at", datetime.now(UTC).isoformat()),
            executor=data.get("executor", ""),
            metadata=dict(data.get("metadata") or {}),
        )


class TaskQueue:
    """Work asked of this agent, and its lifecycle.

    Args:
        provider: Where objects are stored.
        agent_id: This agent, recorded as the submitter of local tasks.
        fingerprint: Its key fingerprint, for the same purpose.
        may_auto_approve: Whether a submitter's work may skip human approval.
        trust_entry: The full trust record for a submitter, or None.
        provider_for: Opens a provider on another agent's directory, for
            submitting work to them.
    """

    def __init__(
        self,
        provider: Any,
        agent_id: str,
        fingerprint: str,
        may_auto_approve: Callable[[str], bool],
        trust_entry: Callable[[str], Any],
        provider_for: Callable[[Path], Any],
        data_path: str | Path | None = None,
    ) -> None:
        self.provider = provider
        self.agent_id = agent_id
        self.fingerprint = fingerprint
        self._may_auto_approve = may_auto_approve
        self._trust_entry = trust_entry
        self._provider_for = provider_for
        self.data_path = Path(data_path) if data_path else None

    def _sign(self, task: Task) -> bool:
        """Attest that this instance wrote this request.

        Only work this instance is itself the submitter of. `publish_task` also
        writes tasks attributed to a connector or to a peer that asked over the
        fleet, and signing those with *our* key would make
        `submitter_public_key` mean something different from one task to the
        next — which is exactly the ambiguity `verify_task` cannot afford. They
        go unsigned and wait, as they did before.

        Best effort otherwise. A queue with no key still takes work; that work
        just waits for a human instead of approving itself, which is the right
        way round — an instance that cannot prove authorship should not be
        acting on its own say-so.
        """
        from lrd.identity.signing import signing_key

        if self.data_path is None or task.submitter_id != self.agent_id:
            return False
        key_path = signing_key(self.data_path, self.agent_id)
        if key_path is None:
            return False
        try:
            public_key = Path(f"{key_path}.pub").read_text().strip()
        except OSError:
            return False
        return sign_task(task, key_path, public_key)

    def submit_task(
        self,
        target_bbs_path: str | Path,
        goal: str,
        context: str = "",
        priority: str = "normal",
        source: str = "agent",
        verifier: str = "",
        executor: str = "",
        compete: list[str] | None = None,
        kind: str = "",
        needs: list[str] | None = None,
        requested_by: str = "",
    ) -> Result[Task]:
        """Submit a task to another agent's BBS.

        In v0, this writes directly to their pending folder.
        In v1+, this could create a PR against their repo.

        Args:
            target_bbs_path: Path to target agent's data directory.
            goal: Task goal description.
            context: Additional context.
            priority: Task priority (low, normal, high, critical).
            source: Origin of the task (agent, webhook, matrix, cron).
            verifier: Optional gate command run after execution (tests, lint).
            executor: Executor profile name; empty lets the policy choose.
            compete: Profiles to race on this goal; a judge elects the winner.
            kind: What sort of work this is, for per-kind delivery rates.

        Returns:
            Result with Task if successful.
        """
        task_id = new_task_id(goal)

        task = Task(
            task_id=task_id,
            submitter_id=self.agent_id,
            submitter_fingerprint=self.fingerprint,
            requested_by=requested_by,
            goal=goal,
            context=context,
            priority=priority,
            source=source,
            verifier=verifier,
            kind=kind,
            executor=executor,
            compete=list(compete or []),
            needs=list(needs or []),
            state=TaskState.PENDING,
        )

        self._sign(task)

        # Write to target's pending folder
        target_provider = self._provider_for(Path(target_bbs_path))
        result = target_provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        if not result.success:
            return Result.fail(result.error or "Failed to submit task")

        return Result.ok(task)

    def publish_task(
        self,
        goal: str,
        submitter_id: str,
        submitter_fingerprint: str,
        context: str = "",
        priority: str = "normal",
        source: str = "agent",
        verifier: str = "",
        executor: str = "",
        compete: list[str] | None = None,
        kind: str = "",
        needs: list[str] | None = None,
        meta: dict[str, str] | None = None,
        depth: int = 0,
    ) -> Result[Task]:
        """Publish a task to this agent's own BBS.

        Used by connectors (webhook, cron, matrix) to submit tasks locally.

        Args:
            goal: Task goal description.
            submitter_id: ID of submitter (e.g., "webhook:github", "cron:daily").
            submitter_fingerprint: Fingerprint for verification.
            context: Additional context (JSON serialized metadata).
            priority: Task priority (low, normal, high, critical).
            source: Origin of the task (agent, webhook, matrix, cron).
            verifier: Optional gate command run after execution (tests, lint).
            executor: Executor profile name; empty lets the policy choose.
            compete: Profiles to race on this goal; a judge elects the winner.
            kind: What sort of work this is, for per-kind delivery rates.

        Returns:
            Result with Task if successful.
        """
        task_id = new_task_id(goal)

        task = Task(
            task_id=task_id,
            submitter_id=submitter_id,
            submitter_fingerprint=submitter_fingerprint,
            goal=goal,
            context=context,
            priority=priority,
            source=source,
            verifier=verifier,
            kind=kind,
            executor=executor,
            compete=list(compete or []),
            needs=list(needs or []),
            meta=dict(meta or {}),
            depth=depth,
            state=TaskState.PENDING,
        )

        self._sign(task)

        result = self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        if not result.success:
            return Result.fail(result.error or "Failed to publish task")

        return Result.ok(task)

    def get_pending_tasks(self) -> list[Task]:
        """Get all pending tasks on this agent's board."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state") == TaskState.PENDING.value,
        )
        if not result.success or result.value is None:
            return []
        return [Task.from_dict(t) for t in result.value]

    #: Most urgent first. `Task.priority` was declared, set by every caller,
    #: and never read — the queue ran in whatever order the provider listed
    #: files, which is by task id, which is by creation time. Harmless until
    #: something needs to jump a backlog: an agent's own evolution proposal is
    #: always the newest task in the queue, so with thirty tickets ahead of it
    #: it simply never ran.
    PRIORITIES = ("critical", "high", "normal", "low")

    def get_approved_tasks(self) -> list[Task]:
        """Approved tasks ready to run: most urgent first, then oldest first."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state") == TaskState.APPROVED.value,
        )
        if not result.success or result.value is None:
            return []
        return sorted((Task.from_dict(t) for t in result.value), key=self._place)

    def _place(self, task: Task) -> tuple[int, float, int, str]:
        """Where a queued task stands: an operator's explicit order first, in
        that order; then most urgent, then oldest."""
        urgency = (
            self.PRIORITIES.index(task.priority)
            if task.priority in self.PRIORITIES
            else len(self.PRIORITIES)
        )
        if task.order is not None:
            return 0, float(task.order), urgency, task.created_at
        return 1, 0.0, urgency, task.created_at

    def queued(self) -> list[Task]:
        """Pending and approved tasks, in the order they would run."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state") in (TaskState.PENDING.value, TaskState.APPROVED.value),
        )
        if not result.success or result.value is None:
            return []
        return sorted((Task.from_dict(t) for t in result.value), key=self._place)

    def reorder(self, task_id: str, move: str) -> Result[list[Task]]:
        """Move a queued task `up`, `down`, to the `top` or the `bottom`.

        The whole queue is given explicit places, so the order shown is the
        order run: moving t-b above t-a holds whatever their priorities. Work
        that arrives later goes after the ordered queue until it is consumed.
        """
        queue = self.queued()
        ids = [t.task_id for t in queue]
        if task_id not in ids:
            return Result.fail(f"{task_id} is not queued; only pending or approved work moves")
        i = ids.index(task_id)
        j = {"up": i - 1, "down": i + 1, "top": 0, "bottom": len(ids) - 1}.get(move)
        if j is None:
            return Result.fail(f"move must be up, down, top or bottom, not {move!r}")
        task = queue.pop(i)
        queue.insert(max(0, min(j, len(queue))), task)
        for place, t in enumerate(queue):
            t.order = float(place)
            self.provider.publish(BBSObjectType.TASK, t.task_id, t.to_dict())
        return Result.ok(queue)

    def _folder(self, state: TaskState) -> str:
        """The directory a state's file lives in.

        States and folders are different namespaces — terminal states share
        `completed/`, and `awaiting_peer` lives in `running/` — so a move has
        to be expressed in folders. Passing a state name where a folder was
        wanted looks for a directory that does not exist, and passing the same
        folder twice makes `move_task` write a file and then unlink it.
        """
        mapper = getattr(self.provider, "_state_to_folder", None)
        return str(mapper(state.value)) if mapper else state.value

    def _restate(self, task: Task, state: TaskState) -> Result[Task]:
        """Move `task` to `state`, relocating its file only if it must."""
        source, target = self._folder(task.state), self._folder(state)
        if source != target:
            moved = self.provider.move_task(task.task_id, source, target)
            if not moved.success:
                return Result.fail(moved.error or "Could not move task")
        task.state = state
        published = self.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())
        if not published.success:
            return Result.fail(published.error or "Could not write task")
        return Result.ok(task)

    def get_awaiting_peer_tasks(self) -> list[Task]:
        """Tasks handed to a peer and waiting on its answer."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state") == TaskState.AWAITING_PEER.value,
        )
        if not result.success or result.value is None:
            return []
        return [Task.from_dict(t) for t in result.value]

    def park_for_peer(self, task_id: str, session: str = "") -> Result[Task]:
        """Set a running task aside until the peer it was handed to answers.

        Delegating used to leave the asking task `running`, which held an
        execution slot for however long the peer took, or else the task was
        completed on the spot and its deliverable never produced. Parking is
        neither: no slot held, nothing claimed finished, and the work visible
        as what it is.

        Args:
            task_id: The task that handed its work to a peer.
            session: The executor session the run left, if it can be resumed.

        Returns:
            The parked task, or a failure naming the state that refused.
        """
        found = self.provider.get(BBSObjectType.TASK, task_id)
        if not found.success or found.value is None:
            return Result.fail(found.error or "Task not found")

        task = Task.from_dict(found.value)
        if task.state is not TaskState.RUNNING:
            return Result.fail(f"Task is not running: {task.state.value}")

        # The claim lock goes with the work. It is being done somewhere else
        # now, and holding it here means the task can never be claimed again —
        # it would sit in `approved` after its answer came back, unclaimable,
        # for ever. `complete_task` and `requeue_running_tasks` both release
        # it for the same reason.
        self.provider.unlock(task_id)
        task.session = session
        return self._restate(task, TaskState.AWAITING_PEER)

    def resume_with_peer_answer(
        self, task_id: str, answer: str, exchange: str = "", question: str = ""
    ) -> Result[Task]:
        """Put a parked task back in the queue, carrying the peer's answer.

        The peer answered the *question*; the deliverable still has to exist
        here, which is what this instance's verifier checks. So the answer is
        an input to a second attempt rather than the end of the task.

        Each exchange resumes the task once: `exchanges` records the first
        answer per message id, so a later result for the same message — a
        retry, a second peer it was re-addressed to — cannot restart it
        again, and is refused naming the first. A task may hold several
        exchanges (ask, continue, ask again); it was one per task, because
        the outbox and the guard were both keyed by the task's id.

        Args:
            task_id: The parked task.
            answer: What the peer returned.
            exchange: The message id answered; the task's own id by default.
            question: What was asked, so a run that cannot resume its session
                knows what the answer answers.

        Returns:
            The re-queued task, or a failure when this exchange was answered.
        """
        found = self.provider.get(BBSObjectType.TASK, task_id)
        if not found.success or found.value is None:
            return Result.fail(found.error or "Task not found")

        task = Task.from_dict(found.value)
        key = exchange or task_id
        if key in task.exchanges:
            return Result.fail(f"message {key} was already answered: {task.exchanges[key][:120]}")
        if task.peer_result and not task.exchanges:
            # Resumed before exchanges were recorded: one answer was the allowance
            return Result.fail("Task has already been resumed with a peer's answer")
        if task.state not in (TaskState.AWAITING_PEER, TaskState.RUNNING):
            return Result.fail(f"Task is not waiting on a peer: {task.state.value}")

        # Belt and braces: a task parked before this release existed, or by
        # any path that forgot, must still be claimable once it comes back.
        self.provider.unlock(task_id)
        asked = f"You asked (message {key}): {question}\n" if question else ""
        task.peer_result = answer
        task.exchanges[key] = answer[:500]
        task.context = (
            f"{task.context}\n\n{asked}A peer answered the part this instance could"
            f" not do (message {key}):\n{answer}\n\nUse it to finish the goal here."
        ).strip()
        return self._restate(task, TaskState.APPROVED)

    def record_peer_answer(
        self,
        task_id: str,
        exchange: str,
        peer: str,
        status: str,
        text: str,
        question: str = "",
    ) -> Result[Task]:
        """Keep a peer's answer to one exchange until the task's join.

        `status` is answered, failed, declined or timeout. The first answer
        per exchange is kept. One that arrives after the join resumed the
        task is kept beside it as `late` and resumes nothing.
        """

        def change(task: Task) -> str:
            held = task.answers.get(exchange)
            late_real = status in ("answered", "failed") and exchange not in task.exchanges
            if held is not None and late_real and held.get("status") == "timeout":
                held = None  # the answer came before the join: it beats the clock
            if held is not None:
                if (
                    exchange in task.exchanges
                    and held.get("status") != "answered"
                    and "late" not in held
                ):
                    held["late"] = {"status": status, "text": text[:2000], "at": _utc_now()}
                    return ""
                return f"message {exchange} already has an answer ({held.get('status')})"
            if exchange in task.exchanges:
                return f"message {exchange} was already answered: {task.exchanges[exchange][:120]}"
            task.answers[exchange] = {
                "peer": peer,
                "status": status,
                "text": text[:4000],
                "question": question[:1000],
                "at": _utc_now(),
            }
            return ""

        return self._update(task_id, change)

    def join_peer_answers(self, task_id: str, group: list[str]) -> Result[Task]:
        """Resume a parked task once, with every answer in `group`: see `settle`."""
        return self.settle(task_id, group)

    def note_fleet_ask(self, task_id: str, message_id: str) -> Result[Task]:
        """Record a fleet ask sent for this task, so the join waits for it."""

        def change(task: Task) -> str:
            if message_id in task.fleet_asks:
                return "already noted"
            task.fleet_asks.append(message_id)
            return ""

        return self._update(task_id, change)

    def settle(self, task_id: str, group: list[str] | None = None) -> Result[Task]:
        """Resume a parked task once, when everything it waits on has an answer.

        It waits on its fleet asks (`fleet_asks`, plus `group`) and on the
        questions it asked people (`asks`) together: whichever answer comes
        last resumes it, with all of them. Refused while the task is not
        parked or anything is still open.
        """
        found = self.provider.get(BBSObjectType.TASK, task_id)
        if not found.success or found.value is None:
            return Result.fail(found.error or "Task not found")
        task = Task.from_dict(found.value)
        if task.state is not TaskState.AWAITING_PEER:
            return Result.fail(f"Task is not waiting on a peer: {task.state.value}")
        task.fleet_asks += [m for m in group or [] if m not in task.fleet_asks]
        fleet = [m for m in task.fleet_asks if m not in task.exchanges]
        human = [m for m in task.asks if m not in task.exchanges]
        missing = [m for m in fleet if m not in task.answers]
        missing += [m for m in human if not task.asks[m].get("answer")]
        if missing:
            return Result.fail(f"still waiting on {', '.join(missing)}")
        answers = {m: task.answers[m] for m in fleet}
        answers |= {m: _person_answer(task.asks[m]) for m in human}
        if not answers:
            return Result.fail("nothing to join: every exchange was already resumed")

        self.provider.unlock(task_id)
        task.context = f"{task.context}\n\n{_joined_text(answers)}".strip()
        task.peer_result = "\n".join(_answer_line(a) for a in answers.values())
        for mid, answer in answers.items():
            task.exchanges[mid] = _answer_line(answer)[:500]
        return self._restate(task, TaskState.APPROVED)

    def _update(self, task_id: str, change: Any) -> Result[Task]:
        """Re-read a task, apply `change(task)`, write it back where it is."""
        found = self.provider.get(BBSObjectType.TASK, task_id)
        if not found.success or found.value is None:
            return Result.fail(found.error or "Task not found")
        task = Task.from_dict(found.value)
        refused = change(task)
        if refused:
            return Result.fail(str(refused))
        self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())
        return Result.ok(task)

    def ask(
        self, task_id: str, message_id: str, question: str, options: list[str], to: str = ""
    ) -> Result[Task]:
        """Record a question the running task asks a person. The run then ends
        its turn and the daemon parks the task until it is answered."""

        def change(task: Task) -> str:
            if task.state is not TaskState.RUNNING:
                return f"only a running task asks; this one is {task.state.value}"
            task.asks[message_id] = {
                "to": to,
                "question": question,
                "options": list(options),
                "asked_at": datetime.now(UTC).isoformat(),
            }
            return ""

        return self._update(task_id, change)

    def record_answer(self, task_id: str, message_id: str, value: str, by: str) -> Result[Task]:
        """Keep an answer on its question. First writer wins, naming the first."""

        def change(task: Task) -> str:
            ask = task.asks.get(message_id)
            if ask is None:
                return f"task {task_id} asked no question {message_id}"
            if ask.get("answer") or message_id in task.exchanges:
                first = ask.get("answer") or task.exchanges.get(message_id, "")
                return f"{message_id} was already answered by {ask.get('answered_by') or 'someone'}: {first[:120]}"
            ask["answer"] = value
            ask["answered_by"] = by
            return ""

        return self._update(task_id, change)

    def add_note(self, task_id: str, by: str, text: str) -> Result[dict[str, Any]]:
        """Add context to a task; the next attempt or resume is given it."""
        note: dict[str, Any] = {}

        def change(task: Task) -> str:
            if task.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.REJECTED):
                return f"task {task_id} is {task.state.value}; reopen it with this note"
            note.update(
                id=len(task.notes) + 1,
                by=by,
                text=text,
                at=datetime.now(UTC).isoformat(),
                delivered=0,
            )
            task.notes.append(note)
            return ""

        added = self._update(task_id, change)
        return Result.ok(note) if added.success else Result.fail(added.error or "")

    def take_notes(self, task_id: str, attempt: int) -> list[dict[str, Any]]:
        """The notes no attempt has seen yet, marked as seen by `attempt`."""
        taken: list[dict[str, Any]] = []

        def change(task: Task) -> str:
            for note in task.notes:
                if not note.get("delivered"):
                    note["delivered"] = attempt
                    taken.append(dict(note))
            return "" if taken else "nothing to deliver"

        self._update(task_id, change)
        return taken

    def get_running_tasks(self) -> list[Task]:
        """Get all currently running tasks."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state") == TaskState.RUNNING.value,
        )
        if not result.success or result.value is None:
            return []
        return [Task.from_dict(t) for t in result.value]

    def get_completed_tasks(self) -> list[Task]:
        """Get all completed tasks (success, failed, or rejected)."""
        result = self.provider.list(
            BBSObjectType.TASK,
            lambda t: t.get("state")
            in [
                TaskState.COMPLETED.value,
                TaskState.FAILED.value,
                TaskState.REJECTED.value,
            ],
        )
        if not result.success or result.value is None:
            return []
        return [Task.from_dict(t) for t in result.value]

    def get_all_tasks(self) -> list[Task]:
        """Get all tasks across all states."""
        result = self.provider.list(BBSObjectType.TASK)
        if not result.success or result.value is None:
            return []
        return [Task.from_dict(t) for t in result.value]

    def get_task(self, task_id: str) -> Result[Task]:
        """Get a specific task by ID.

        Args:
            task_id: Task ID to retrieve.

        Returns:
            Result with Task if found.
        """
        result = self.provider.get(BBSObjectType.TASK, task_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "Task not found")
        return Result.ok(Task.from_dict(result.value))

    def approve_task(self, task_id: str, approved_by: str = "human") -> Result[Task]:
        """Approve a pending task."""
        # Get the task
        result = self.provider.get(BBSObjectType.TASK, task_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "Task not found")

        task = Task.from_dict(result.value)

        if task.state != TaskState.PENDING:
            return Result.fail(f"Task not pending: {task.state.value}")

        # A human, a delegated submitter, or this instance approving the work
        # it queued for itself. The last one is what lets the loop close: an
        # evolution proposal is generated by the agent and would otherwise wait
        # for a person who is not there.
        # A person is a human: `person:<name>` is an approval the command
        # layer already checked against the people record, kept by name.
        if (
            approved_by != "human"
            and not approved_by.startswith("person:")
            and not self._is_own_work(task)
            and not self._may_auto_approve(task.submitter_id)
        ):
            return Result.fail(f"Cannot auto-approve: {task.submitter_id} is not delegated")

        # Update task
        task.state = TaskState.APPROVED
        task.approved_at = datetime.now(UTC).isoformat()
        task.approved_by = approved_by

        # Move to approved folder
        move_result = self.provider.move_task(task_id, "pending", "approved")
        if not move_result.success:
            return Result.fail(move_result.error or "Failed to move task")

        # Update with new state
        self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        return Result.ok(task)

    def reject_task(self, task_id: str, reason: str = "") -> Result[Task]:
        """Reject a task that has not started yet.

        Rejecting used to move the file out of `pending/` unconditionally. For
        an *approved* task that move failed, its return was not checked, and
        the publish below then wrote a second copy under `completed/` — so the
        task existed twice, `approved/` said approved and `completed/` said
        rejected, and the daemon went on running it from `approved/` while the
        caller was told the rejection succeeded. Moving from the state the task
        is actually in is what keeps one task one file.

        The reason is kept on the task. It was discarded, so a requester
        learned only that the answer was no — and a peer whose work was
        rejected learned nothing at all, and waited out its re-address timeout
        for a decision already made (the fleet connector now publishes it).

        Args:
            task_id: Task ID to reject.
            reason: Why; stored on the task and sent to a peer that asked.

        Returns:
            The rejected task, or a failure naming the state that refused —
            work already running or finished is past the point of rejection,
            and saying so beats a success that did nothing.
        """
        result = self.provider.get(BBSObjectType.TASK, task_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "Task not found")

        task = Task.from_dict(result.value)
        if task.state not in (TaskState.PENDING, TaskState.APPROVED):
            return Result.fail(f"Task cannot be rejected from {task.state.value}")

        moved = self.provider.move_task(task_id, task.state.value, "completed")
        if not moved.success:
            return Result.fail(moved.error or "Could not move task")

        # `move_task` stamps the folder name onto the state, so the record
        # would read "completed"; republish to say what actually happened.
        task.state = TaskState.REJECTED
        task.reason = reason
        task.completed_at = datetime.now(UTC).isoformat()
        self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        return Result.ok(task)

    def claim_task(self, task_id: str) -> Result[Task]:
        """Claim an approved task for execution."""
        # Try to acquire lock
        lock_result = self.provider.lock(task_id)
        if not lock_result.success:
            return Result.fail(f"Task already claimed: {task_id}")

        result = self.provider.get(BBSObjectType.TASK, task_id)
        if not result.success or result.value is None:
            self.provider.unlock(task_id)
            return Result.fail(result.error or "Task not found")

        task = Task.from_dict(result.value)

        if task.state != TaskState.APPROVED:
            self.provider.unlock(task_id)
            return Result.fail(f"Task not approved: {task.state.value}")

        # Update state
        task.state = TaskState.RUNNING
        task.started_at = datetime.now(UTC).isoformat()

        # Move to running
        self.provider.move_task(task_id, "approved", "running")
        self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        return Result.ok(task)

    def requeue_running_tasks(self) -> list[Task]:
        """Return every running task to the approved queue.

        For daemon startup: one daemon per instance is the only legitimate
        topology, so anything still 'running' at startup was orphaned by a
        dead daemon and must be re-executed rather than sit stuck forever.

        Returns:
            The tasks that were requeued.
        """
        requeued: list[Task] = []
        for task in self.get_running_tasks():
            self.requeue_task(task)
            requeued.append(task)
        return requeued

    def requeue_task(self, task: Task) -> None:
        """Return one running task to the approved queue, as if never claimed."""
        task.state = TaskState.APPROVED
        task.started_at = None
        self.provider.move_task(task.task_id, "running", "approved")
        self.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())
        self.provider.unlock(task.task_id)

    def complete_task(
        self,
        task_id: str,
        outcome: str,
        summary: str,
        output: str = "",
        error: str | None = None,
        executor: str = "",
        metadata: dict[str, Any] | None = None,
        headline: str = "",
    ) -> Result[TaskResult]:
        """Mark a task as complete and publish result.

        Args:
            executor: The executor adapter that did the work (recorded on the
                result so outcomes can be compared per executor).
            headline: One line for listings. Derived from the executor's
                `LRD-HEADLINE:` marker when not given, so a caller cannot
                forget it.
            metadata: Executor-side record of the run (the gate record —
                verifier command, attempts, pass/fail — and usage). Stored on
                the result so the outcome can be audited without re-running
                the verifier.
        """
        result = self.provider.get(BBSObjectType.TASK, task_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "Task not found")

        task = Task.from_dict(result.value)

        # Work parked with a peer is in flight too — just not here — and the
        # peer's answer is exactly what finishes it. Both states keep their
        # file in `running/`, so the move below is the same either way.
        if task.state not in (TaskState.RUNNING, TaskState.AWAITING_PEER):
            return Result.fail(f"Task not running: {task.state.value}")

        # Create result
        result_id = f"result-{task_id}"
        task_result = TaskResult(
            result_id=result_id,
            task_id=task_id,
            executor_id=self.agent_id,
            executor=executor,
            outcome=outcome,
            summary=summary,
            headline=headline or headline_from(summary, output),
            output=output[:10000],  # Truncate output
            error=error,
            metadata=dict(metadata or {}),
        )

        # Publish result
        pub_result = self.provider.publish(BBSObjectType.RESULT, result_id, task_result.to_dict())
        if not pub_result.success:
            return Result.fail(pub_result.error or "Failed to publish result")

        # Update task
        task.state = TaskState.COMPLETED if outcome == "success" else TaskState.FAILED
        task.completed_at = datetime.now(UTC).isoformat()
        task.result_id = result_id
        task.headline = task_result.headline

        # Move to completed
        self.provider.move_task(task_id, "running", "completed")
        self.provider.publish(BBSObjectType.TASK, task_id, task.to_dict())

        # Release lock
        self.provider.unlock(task_id)

        return Result.ok(task_result)

    #: Sources an instance uses for work it generates for itself — evolution
    #: proposals and the evaluator's follow-up goals. Both are bounded
    #: elsewhere (branch limits and the replay gate; `max_followup_depth`).
    #: Work an instance raises for itself. `maintenance:` was missing, and the
    #: job it names — dreaming, memory maintenance — is queued by the daemon
    #: on a cadence and then approved by nobody, so they sat in `pending` until
    #: a human noticed. Memory maintenance had never run on its own.
    # Of everything this instance signs, only the work it raised for itself
    # runs without a human. `maintenance:` was missing for a month and memory
    # maintenance sat in `pending` the whole time — a cadence that needs a
    # human is not a cadence, and the same is true of a repair loop. `repair:`
    # and `investigate:` are here on the same argument and a narrower one:
    # neither can merge anything. A repair task is gated by the reproduction
    # that filed it and, being Tier 0, still needs a human to merge; an
    # investigation produces a finding and changes nothing at all.
    SELF_SOURCES = (
        "evolution:",
        "followup:",
        "maintenance:",
        "repair:",
        "investigate:",
    )

    def _is_own_work(self, task: Task) -> bool:
        """Did this instance queue this for itself?

        An instance does not record trust in itself, so work it generates
        arrives from a submitter it has never heard of and waits forever for a
        human. That is fine for a queue and fatal for a loop: the first
        autonomous run stalled with an evolution proposal and a follow-up goal
        both sitting in `pending` while the daemon idled.

        The name and the source still have to match, and they are no longer
        what decides it. Both are public strings, so a task file dropped into
        the pending folder could always claim them — which is the hole. The
        signature is the boundary now: only the holder of this instance's key
        can produce one over this exact request. What the two strings still do
        is bound the scope, of everything this instance signs, to the work it
        raised for itself; a connector's task is signed too, and still waits.
        """
        return (
            task.submitter_id == self.agent_id
            and task.source.startswith(self.SELF_SOURCES)
            and verify_task(task, self.fingerprint)
        )

    def auto_approve_tasks(self) -> list[Task]:
        """Approve what delegated agents, and this instance, asked for.

        Every route through here now needs a signature. Anything else — an
        unsigned file, or one signed by a key the trust record does not name —
        is left pending rather than rejected, so a queue that predates signing
        keeps working; it just needs a human to release each task.
        """
        approved: list[Task] = []

        for task in self.get_pending_tasks():
            # A mismatch here is a claim we can disprove outright, so say so.
            trust = self._trust_entry(task.submitter_id)
            if trust and trust.fingerprint != task.submitter_fingerprint:
                self.reject_task(task.task_id, "Fingerprint mismatch")
                continue

            if not self._approvable(task, trust):
                continue
            result = self.approve_task(task.task_id, approved_by=self.agent_id)
            if result.success and result.value is not None:
                approved.append(result.value)

        return approved

    def _approvable(self, task: Task, trust: Any) -> bool:
        """May this task run without a human?

        Delegated trust says *who* may skip approval; the signature says the
        request really came from them. The fingerprint the signature is checked
        against is the one on the trust record, never the one the task carries
        — a task that names its own authority proves nothing.
        """
        if self._is_own_work(task):
            return True
        if not self._may_auto_approve(task.submitter_id):
            return False
        return trust is not None and verify_task(task, trust.fingerprint)

    def get_result(self, result_id: str) -> Result[TaskResult]:
        """Get a task result by ID.

        Args:
            result_id: Result ID to retrieve.

        Returns:
            Result with TaskResult if found.
        """
        result = self.provider.get(BBSObjectType.RESULT, result_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "Result not found")
        return Result.ok(TaskResult.from_dict(result.value))

    def get_all_results(self) -> list[TaskResult]:
        """Get all task results."""
        result = self.provider.list(BBSObjectType.RESULT)
        if not result.success or result.value is None:
            return []
        return [TaskResult.from_dict(r) for r in result.value]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _answer_line(answer: dict[str, Any]) -> str:
    """One exchange's outcome: the answer, or why there is none."""
    peer, status, text = answer.get("peer", "?"), answer.get("status", ""), answer.get("text", "")
    if status == "answered":
        return str(text)
    why = f"{status}: {text}" if text else status
    return f"no answer from {peer} ({why})"


def _person_answer(ask: dict[str, Any]) -> dict[str, Any]:
    """A person's answer to a task's question, in the shape of a peer's."""
    return {
        "peer": ask.get("answered_by") or "a person",
        "status": "answered",
        "text": str(ask.get("answer", "")),
        "question": ask.get("question", ""),
    }


def _joined_text(answers: dict[str, dict[str, Any]]) -> str:
    """What a resumed run is told: one answer as before, several as a list."""
    if len(answers) == 1:
        ((mid, answer),) = answers.items()
        question = answer.get("question", "")
        asked = f"You asked (message {mid}): {question}\n" if question else ""
        return (
            f"{asked}A peer answered the part this instance could not do (message {mid}):\n"
            f"{_answer_line(answer)}\n\nUse it to finish the goal here."
        )
    lines = [f"You asked {len(answers)} questions. The answers:"]
    for mid, answer in answers.items():
        lines.append(f"\n- {answer.get('peer', '?')} (message {mid})")
        if answer.get("question"):
            lines.append(f"  asked: {answer['question']}")
        lines.append(f"  {_answer_line(answer)}")
    lines.append("\nUse them to finish the goal here, and say which gave no answer.")
    return "\n".join(lines)
