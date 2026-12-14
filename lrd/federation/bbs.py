"""BBS (Bulletin Board System) Federation.

Git-based federation where each agent has a bulletin board (Git repo folder)
that other agents can read from and submit to via PRs.

Architecture:
- Each agent maintains a `.bbs/` folder in their data repo
- Discovery: Agents publish BotCards to their board
- Tasks: Other agents submit Task requests via PRs
- Trust: Agents maintain a trust list of other agent fingerprints
- Results: Task outcomes posted back to the board

No external services required - just Git.
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from lrd.core.result import Result
from lrd.federation.queue import (
    BBSObjectType,
    Task,
    TaskQueue,
    TaskResult,
    TaskState,
)

# The queue moved to `queue.py`; these stay importable from here because every
# caller already reaches for them through the board, and a rename of the import
# path is churn with nothing behind it.
__all__ = [
    "BBS",
    "BBSObjectType",
    "BBSProvider",
    "BotCard",
    "GitBBSProvider",
    "Task",
    "TaskQueue",
    "TaskResult",
    "TaskState",
    "TrustEntry",
    "TrustLevel",
]


class TrustLevel(Enum):
    """Trust levels for other agents."""

    NONE = "none"  # Unknown agent
    PENDING = "pending"  # Trust requested, awaiting approval
    TRUSTED = "trusted"  # Can submit tasks (requires human approval)
    DELEGATED = "delegated"  # Can submit and auto-approve tasks


@dataclass
class BotCard:
    """Agent identity card published to the board.

    Other agents read this to discover capabilities and contact info.
    """

    agent_id: str  # Unique identifier (e.g., "atlas-ops")
    fingerprint: str  # SHA256 of public key
    name: str  # Human-readable name
    description: str  # What this agent does
    capabilities: list[str]  # What it can do (e.g., ["k8s", "monitoring"])
    skills: list[str] = field(default_factory=list)  # Skills this agent has
    endpoint: str | None = None  # Git repo URL for this agent's board
    parent_id: str | None = None  # Parent agent if spawned
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    version: str = "1.0.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": BBSObjectType.BOTCARD.value,
            "agent_id": self.agent_id,
            "fingerprint": self.fingerprint,
            "name": self.name,
            "description": self.description,
            "capabilities": self.capabilities,
            "skills": self.skills,
            "endpoint": self.endpoint,
            "parent_id": self.parent_id,
            "created_at": self.created_at,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BotCard":
        return cls(
            agent_id=data["agent_id"],
            fingerprint=data["fingerprint"],
            name=data["name"],
            description=data["description"],
            capabilities=data.get("capabilities", []),
            skills=data.get("skills", []),
            endpoint=data.get("endpoint"),
            parent_id=data.get("parent_id"),
            created_at=data.get("created_at", datetime.now(UTC).isoformat()),
            version=data.get("version", "1.0.0"),
        )


@dataclass
class TrustEntry:
    """Trust relationship with another agent."""

    agent_id: str
    fingerprint: str
    level: TrustLevel
    granted_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    granted_by: str = "human"  # "human" or parent agent_id
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "fingerprint": self.fingerprint,
            "level": self.level.value,
            "granted_at": self.granted_at,
            "granted_by": self.granted_by,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrustEntry":
        return cls(
            agent_id=data["agent_id"],
            fingerprint=data["fingerprint"],
            level=TrustLevel(data.get("level", "none")),
            granted_at=data.get("granted_at", datetime.now(UTC).isoformat()),
            granted_by=data.get("granted_by", "human"),
            note=data.get("note", ""),
        )


class BBSProvider(Protocol):
    """Interface for BBS storage providers.

    Allows different backends: local Git, remote Git, or future options.
    """

    def publish(self, obj_type: BBSObjectType, obj_id: str, data: dict[str, Any]) -> Result[str]:
        """Publish an object to the board. Returns object path."""
        ...

    def get(self, obj_type: BBSObjectType, obj_id: str) -> Result[dict[str, Any]]:
        """Get an object from the board."""
        ...

    def list(
        self, obj_type: BBSObjectType, filter_fn: Any | None = None
    ) -> Result[list[dict[str, Any]]]:
        """List objects of a type, optionally filtered."""
        ...

    def delete(self, obj_type: BBSObjectType, obj_id: str) -> Result[bool]:
        """Delete an object from the board."""
        ...

    def lock(self, obj_id: str) -> Result[bool]:
        """Acquire lock on an object (for task claiming)."""
        ...

    def unlock(self, obj_id: str) -> Result[bool]:
        """Release lock on an object."""
        ...


class GitBBSProvider:
    """Git-based BBS provider.

    Folder layout:
    .bbs/
    ├── botcard.json          # This agent's identity
    ├── trust.json            # Trust list
    ├── tasks/
    │   ├── pending/          # New tasks awaiting approval
    │   ├── approved/         # Approved, ready to run
    │   ├── running/          # Currently executing (locked)
    │   └── completed/        # Done (success/failed/rejected)
    ├── results/              # Task outcomes
    ├── inbox/                # Messages from other agents
    └── locks/                # Lock files for coordination
    """

    def __init__(self, data_path: str | Path):
        self.data_path = Path(data_path)
        self.bbs_path = self.data_path / ".bbs"
        self._ensure_structure()

    def _ensure_structure(self) -> None:
        """Create BBS folder structure if needed."""
        dirs = [
            self.bbs_path,
            self.bbs_path / "tasks" / "pending",
            self.bbs_path / "tasks" / "approved",
            self.bbs_path / "tasks" / "running",
            self.bbs_path / "tasks" / "completed",
            self.bbs_path / "results",
            self.bbs_path / "inbox",
            self.bbs_path / "locks",
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    def _state_to_folder(self, state: str) -> str:
        """Map task state to folder name.

        The folder structure has: pending, approved, running, completed
        Terminal states (completed, failed, rejected) all go in 'completed'.
        """
        if state in ("completed", "failed", "rejected"):
            return "completed"
        if state in ("pending", "approved", "running"):
            return state
        # Work parked with a peer is in flight, just not here — it keeps
        # `pending/` meaning "waiting for approval" rather than overloading it.
        if state == "awaiting_peer":
            return "running"
        return "pending"  # Default

    def _type_to_path(self, obj_type: BBSObjectType, obj_id: str, state: str = "") -> Path:
        """Convert object type and ID to file path."""
        if obj_type == BBSObjectType.BOTCARD:
            return self.bbs_path / "botcard.json"
        elif obj_type == BBSObjectType.TASK:
            folder = self._state_to_folder(state) if state else "pending"
            return self.bbs_path / "tasks" / folder / f"{obj_id}.json"
        elif obj_type == BBSObjectType.RESULT:
            return self.bbs_path / "results" / f"{obj_id}.json"
        elif obj_type == BBSObjectType.MESSAGE:
            return self.bbs_path / "inbox" / f"{obj_id}.json"
        elif obj_type == BBSObjectType.APPROVAL:
            return self.bbs_path / "trust.json"
        else:
            return self.bbs_path / f"{obj_id}.json"

    def publish(self, obj_type: BBSObjectType, obj_id: str, data: dict[str, Any]) -> Result[str]:
        """Publish an object to the board."""
        try:
            # For tasks, determine state from data
            state = data.get("state", "pending") if obj_type == BBSObjectType.TASK else ""
            path = self._type_to_path(obj_type, obj_id, state)

            # Write atomically
            tmp_path = path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(data, indent=2))
            tmp_path.rename(path)

            return Result.ok(str(path.relative_to(self.data_path)))
        except Exception as e:
            return Result.fail(str(e))

    def get(self, obj_type: BBSObjectType, obj_id: str) -> Result[dict[str, Any]]:
        """Get an object from the board."""
        try:
            # For tasks, search all state directories
            if obj_type == BBSObjectType.TASK:
                for state in ["pending", "approved", "running", "completed"]:
                    path = self._type_to_path(obj_type, obj_id, state)
                    if path.exists():
                        return Result.ok(json.loads(path.read_text()))
                return Result.fail(f"Task not found: {obj_id}")

            path = self._type_to_path(obj_type, obj_id)
            if not path.exists():
                return Result.fail(f"Object not found: {obj_type.value}/{obj_id}")
            return Result.ok(json.loads(path.read_text()))
        except Exception as e:
            return Result.fail(str(e))

    def list(
        self, obj_type: BBSObjectType, filter_fn: Any | None = None
    ) -> Result[list[dict[str, Any]]]:
        """List objects of a type.

        A file that is not one of these objects is skipped rather than allowed
        to fail the listing. The board lives inside the instance's data
        directory, which the executor can write to, so a stray file there is an
        ordinary event — and one of them used to take the whole queue down:
        `get_all_tasks` raised `KeyError: 'task_id'` and the daemon could no
        longer read its own work. Measured in a live run, where an agent
        investigating its environment left a `probe.json` in `tasks/pending/`.
        """

        def readable(path: Path, required: str = "") -> dict[str, Any] | None:
            """The object in `path`, or None when it is not one.

            `required` names the field that identifies the kind — anything
            lacking it is some other file that happens to end in `.json`.
            Messages have no producer yet and so no defined shape; for those
            being a JSON object is the whole test.
            """
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                return None
            if not isinstance(data, dict):
                return None
            return data if not required or required in data else None

        try:
            results = []

            if obj_type == BBSObjectType.TASK:
                # List from all state directories
                for state in ["pending", "approved", "running", "completed"]:
                    state_dir = self.bbs_path / "tasks" / state
                    for f in state_dir.glob("*.json"):
                        data = readable(f, "task_id")
                        if data is not None and (filter_fn is None or filter_fn(data)):
                            results.append(data)
            elif obj_type == BBSObjectType.RESULT:
                for f in (self.bbs_path / "results").glob("*.json"):
                    data = readable(f, "result_id")
                    if data is not None and (filter_fn is None or filter_fn(data)):
                        results.append(data)
            elif obj_type == BBSObjectType.MESSAGE:
                for f in (self.bbs_path / "inbox").glob("*.json"):
                    data = readable(f)
                    if data is not None and (filter_fn is None or filter_fn(data)):
                        results.append(data)
            elif obj_type == BBSObjectType.BOTCARD:
                path = self.bbs_path / "botcard.json"
                if path.exists():
                    results.append(json.loads(path.read_text()))

            return Result.ok(results)
        except Exception as e:
            return Result.fail(str(e))

    def delete(self, obj_type: BBSObjectType, obj_id: str) -> Result[bool]:
        """Delete an object from the board."""
        try:
            if obj_type == BBSObjectType.TASK:
                for state in ["pending", "approved", "running", "completed"]:
                    path = self._type_to_path(obj_type, obj_id, state)
                    if path.exists():
                        path.unlink()
                        return Result.ok(True)
                return Result.fail(f"Task not found: {obj_id}")

            path = self._type_to_path(obj_type, obj_id)
            if path.exists():
                path.unlink()
                return Result.ok(True)
            return Result.fail(f"Object not found: {obj_id}")
        except Exception as e:
            return Result.fail(str(e))

    def lock(self, obj_id: str) -> Result[bool]:
        """Acquire lock on an object."""
        lock_path = self.bbs_path / "locks" / f"{obj_id}.lock"
        try:
            # Atomic create - fails if exists
            lock_path.touch(exist_ok=False)
            return Result.ok(True)
        except FileExistsError:
            return Result.fail(f"Object already locked: {obj_id}")
        except Exception as e:
            return Result.fail(str(e))

    def unlock(self, obj_id: str) -> Result[bool]:
        """Release lock on an object."""
        lock_path = self.bbs_path / "locks" / f"{obj_id}.lock"
        try:
            if lock_path.exists():
                lock_path.unlink()
            return Result.ok(True)
        except Exception as e:
            return Result.fail(str(e))

    def move_task(self, task_id: str, from_state: str, to_state: str) -> Result[bool]:
        """Move a task between state directories."""
        try:
            src = self.bbs_path / "tasks" / from_state / f"{task_id}.json"
            dst = self.bbs_path / "tasks" / to_state / f"{task_id}.json"

            if not src.exists():
                return Result.fail(f"Task not in {from_state}: {task_id}")

            # Move first, then update in place. Written to the new folder and
            # then removed from the old one, a task was briefly in both, and a
            # state snapshot taken then carried it twice. A rename leaves it in
            # exactly one folder at every instant.
            from lrd.core.staterepo import write_atomic

            data = json.loads(src.read_text())
            data["state"] = to_state
            src.replace(dst)
            write_atomic(dst, json.dumps(data, indent=2))

            return Result.ok(True)
        except Exception as e:
            return Result.fail(str(e))


def _delegate(name: str) -> Any:
    """Forward a call to this board's task queue, keeping the signature."""

    def call(self: "BBS", *args: Any, **kwargs: Any) -> Any:
        return getattr(self.tasks, name)(*args, **kwargs)

    call.__name__ = name
    return call


class BBS:
    """Main BBS interface for an agent.

    Handles:
    - Publishing own BotCard
    - Managing trust list
    - Processing incoming tasks
    - Submitting tasks to other agents
    """

    def __init__(self, data_path: str | Path, agent_id: str, fingerprint: str):
        self.data_path = Path(data_path)
        self.agent_id = agent_id
        self.fingerprint = fingerprint
        self.provider = GitBBSProvider(self.data_path)
        self._trust_cache: dict[str, TrustEntry] | None = None
        # The queue asks trust two questions and is handed the answers, rather
        # than the register — so "who may ask" and "what was asked" stay apart.
        self.tasks = TaskQueue(
            provider=self.provider,
            agent_id=agent_id,
            fingerprint=fingerprint,
            may_auto_approve=lambda submitter: self.get_trust(submitter) is TrustLevel.DELEGATED,
            trust_entry=lambda submitter: self._load_trust().get(submitter),
            provider_for=GitBBSProvider,
            data_path=self.data_path,
        )

    # === Identity ===

    def publish_botcard(
        self,
        name: str,
        description: str,
        capabilities: list[str],
        skills: list[str] | None = None,
        endpoint: str | None = None,
        parent_id: str | None = None,
    ) -> Result[BotCard]:
        """Publish this agent's BotCard."""
        card = BotCard(
            agent_id=self.agent_id,
            fingerprint=self.fingerprint,
            name=name,
            description=description,
            capabilities=capabilities,
            skills=skills or [],
            endpoint=endpoint,
            parent_id=parent_id,
        )

        result = self.provider.publish(BBSObjectType.BOTCARD, self.agent_id, card.to_dict())
        if not result.success:
            return Result.fail(result.error or "Failed to publish BotCard")

        return Result.ok(card)

    def get_botcard(self) -> Result[BotCard]:
        """Get this agent's BotCard."""
        result = self.provider.get(BBSObjectType.BOTCARD, self.agent_id)
        if not result.success or result.value is None:
            return Result.fail(result.error or "BotCard not found")
        return Result.ok(BotCard.from_dict(result.value))

    # === Trust Management ===

    def _load_trust(self) -> dict[str, TrustEntry]:
        """Load trust list from file."""
        trust_path = self.provider.bbs_path / "trust.json"
        if not trust_path.exists():
            return {}

        try:
            data = json.loads(trust_path.read_text())
            return {
                entry["agent_id"]: TrustEntry.from_dict(entry) for entry in data.get("trusted", [])
            }
        except Exception:
            return {}

    def _save_trust(self, trust: dict[str, TrustEntry]) -> Result[bool]:
        """Save trust list to file."""
        trust_path = self.provider.bbs_path / "trust.json"
        try:
            data = {"trusted": [e.to_dict() for e in trust.values()]}
            from lrd.core.staterepo import write_atomic

            write_atomic(trust_path, json.dumps(data, indent=2))
            self._trust_cache = trust
            return Result.ok(True)
        except Exception as e:
            return Result.fail(str(e))

    def get_trust(self, agent_id: str) -> TrustLevel:
        """Get trust level for an agent."""
        if self._trust_cache is None:
            self._trust_cache = self._load_trust()

        entry = self._trust_cache.get(agent_id)
        if entry is None and ":" in agent_id:
            # `cron:*` covers `cron:<schedule>`; without it no schedule auto-approved.
            entry = self._trust_cache.get(agent_id.split(":", 1)[0] + ":*")
        return entry.level if entry else TrustLevel.NONE

    def set_trust(
        self,
        agent_id: str,
        fingerprint: str,
        level: TrustLevel,
        granted_by: str = "human",
        note: str = "",
    ) -> Result[TrustEntry]:
        """Set trust level for an agent."""
        trust = self._load_trust()

        entry = TrustEntry(
            agent_id=agent_id,
            fingerprint=fingerprint,
            level=level,
            granted_by=granted_by,
            note=note,
        )
        trust[agent_id] = entry

        result = self._save_trust(trust)
        if not result.success:
            return Result.fail(result.error or "Failed to save trust")

        return Result.ok(entry)

    def list_trusted(self, min_level: TrustLevel = TrustLevel.TRUSTED) -> list[TrustEntry]:
        """List agents with at least the given trust level."""
        trust = self._load_trust()
        levels = {
            TrustLevel.NONE: 0,
            TrustLevel.PENDING: 1,
            TrustLevel.TRUSTED: 2,
            TrustLevel.DELEGATED: 3,
        }
        min_val = levels[min_level]
        return [e for e in trust.values() if levels[e.level] >= min_val]

    def list_trust(self) -> list[TrustEntry]:
        """List all trust entries.

        Returns:
            List of all TrustEntry objects.
        """
        trust = self._load_trust()
        return list(trust.values())

    def remove_trust(self, agent_id: str) -> Result[bool]:
        """Remove trust for an agent.

        Args:
            agent_id: Agent ID to remove.

        Returns:
            Result with True if removed, error if not found.
        """
        trust = self._load_trust()
        if agent_id not in trust:
            return Result.fail(f"Agent not found in trust list: {agent_id}")

        del trust[agent_id]
        result = self._save_trust(trust)
        if not result.success:
            return Result.fail(result.error or "Failed to save trust")

        return Result.ok(True)

    # === Task Submission (to other agents) ===

    # === Tasks ===

    # Delegated to TaskQueue, which owns the lifecycle. BBS stays the one
    # object callers hold, so moving the queue out changed no call site.

    submit_task = _delegate("submit_task")
    publish_task = _delegate("publish_task")
    get_pending_tasks = _delegate("get_pending_tasks")
    get_approved_tasks = _delegate("get_approved_tasks")
    get_running_tasks = _delegate("get_running_tasks")
    get_awaiting_peer_tasks = _delegate("get_awaiting_peer_tasks")
    park_for_peer = _delegate("park_for_peer")
    record_peer_answer = _delegate("record_peer_answer")
    note_sent = _delegate("note_sent")
    settle = _delegate("settle")
    ask = _delegate("ask")
    record_answer = _delegate("record_answer")
    add_note = _delegate("add_note")
    take_notes = _delegate("take_notes")
    queued = _delegate("queued")
    reorder = _delegate("reorder")
    get_completed_tasks = _delegate("get_completed_tasks")
    get_all_tasks = _delegate("get_all_tasks")
    get_task = _delegate("get_task")
    approve_task = _delegate("approve_task")
    reject_task = _delegate("reject_task")
    claim_task = _delegate("claim_task")
    requeue_running_tasks = _delegate("requeue_running_tasks")
    requeue_task = _delegate("requeue_task")
    complete_task = _delegate("complete_task")
    auto_approve_tasks = _delegate("auto_approve_tasks")
    get_result = _delegate("get_result")
    get_all_results = _delegate("get_all_results")


# === Remote Git Operations (for cross-repo federation) ===
