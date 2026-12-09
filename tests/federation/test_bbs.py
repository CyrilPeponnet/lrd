"""Tests for BBS (Bulletin Board System) federation."""

from pathlib import Path
from typing import Any

from lrd.federation.bbs import (
    BBS,
    BBSObjectType,
    BotCard,
    GitBBSProvider,
    Task,
    TaskState,
    TrustLevel,
)


def keyed_bbs(data_path: Path, agent_id: str) -> BBS:
    """A BBS whose instance holds a real key.

    Every instance `lrd create` makes has one, and the signature is what
    auto-approval now rests on, so a fixture without a key builds a world the
    code never sees — the same mistake that hid the `signing_key` bug.
    """
    from lrd.identity.signing import fingerprint_of_public_key, generate_keypair

    public_key = generate_keypair(data_path / "private" / "keys" / f"{agent_id}_ed25519")
    return BBS(
        data_path,
        agent_id=agent_id,
        fingerprint=fingerprint_of_public_key(public_key),
    )


class TestGitBBSProvider:
    """Tests for GitBBSProvider."""

    def test_creates_folder_structure(self, temp_dir: Path) -> None:
        """Test that provider creates required folders."""
        GitBBSProvider(temp_dir)

        assert (temp_dir / ".bbs").exists()
        assert (temp_dir / ".bbs" / "tasks" / "pending").exists()
        assert (temp_dir / ".bbs" / "tasks" / "approved").exists()
        assert (temp_dir / ".bbs" / "tasks" / "running").exists()
        assert (temp_dir / ".bbs" / "tasks" / "completed").exists()
        assert (temp_dir / ".bbs" / "results").exists()
        assert (temp_dir / ".bbs" / "inbox").exists()
        assert (temp_dir / ".bbs" / "locks").exists()

    def test_publish_and_get_botcard(self, temp_dir: Path) -> None:
        """Test publishing and retrieving a BotCard."""
        provider = GitBBSProvider(temp_dir)

        card_data = {
            "type": "botcard",
            "agent_id": "test-agent",
            "fingerprint": "SHA256:abc123",
            "name": "Test Agent",
            "description": "A test agent",
            "capabilities": ["testing"],
        }

        result = provider.publish(BBSObjectType.BOTCARD, "test-agent", card_data)
        assert result.success

        get_result = provider.get(BBSObjectType.BOTCARD, "test-agent")
        assert get_result.success
        assert get_result.value is not None
        assert get_result.value["agent_id"] == "test-agent"

    def test_publish_and_get_task(self, temp_dir: Path) -> None:
        """Test publishing and retrieving a task."""
        provider = GitBBSProvider(temp_dir)

        task_data = {
            "type": "task",
            "task_id": "task-001",
            "submitter_id": "agent-a",
            "submitter_fingerprint": "SHA256:aaa",
            "goal": "Test goal",
            "state": "pending",
        }

        result = provider.publish(BBSObjectType.TASK, "task-001", task_data)
        assert result.success

        get_result = provider.get(BBSObjectType.TASK, "task-001")
        assert get_result.success
        assert get_result.value is not None
        assert get_result.value["task_id"] == "task-001"

    def test_move_task_between_states(self, temp_dir: Path) -> None:
        """Test moving a task between state folders."""
        provider = GitBBSProvider(temp_dir)

        task_data = {
            "type": "task",
            "task_id": "task-002",
            "submitter_id": "agent-a",
            "submitter_fingerprint": "SHA256:aaa",
            "goal": "Move me",
            "state": "pending",
        }

        provider.publish(BBSObjectType.TASK, "task-002", task_data)

        # Move from pending to approved
        move_result = provider.move_task("task-002", "pending", "approved")
        assert move_result.success

        # Verify task is now in approved
        assert not (temp_dir / ".bbs" / "tasks" / "pending" / "task-002.json").exists()
        assert (temp_dir / ".bbs" / "tasks" / "approved" / "task-002.json").exists()

    def test_lock_and_unlock(self, temp_dir: Path) -> None:
        """Test task locking mechanism."""
        provider = GitBBSProvider(temp_dir)

        # First lock should succeed
        lock_result = provider.lock("task-003")
        assert lock_result.success

        # Second lock should fail
        lock_result2 = provider.lock("task-003")
        assert not lock_result2.success

        # Unlock should succeed
        unlock_result = provider.unlock("task-003")
        assert unlock_result.success

        # Now lock should work again
        lock_result3 = provider.lock("task-003")
        assert lock_result3.success


class TestBotCard:
    """Tests for BotCard dataclass."""

    def test_to_dict_and_from_dict(self) -> None:
        """Test BotCard serialization."""
        card = BotCard(
            agent_id="test-agent",
            fingerprint="SHA256:abc",
            name="Test Agent",
            description="A test",
            capabilities=["skill1", "skill2"],
            endpoint="git@github.com:test/repo.git",
            parent_id="parent-agent",
        )

        data = card.to_dict()
        assert data["agent_id"] == "test-agent"
        assert data["capabilities"] == ["skill1", "skill2"]

        restored = BotCard.from_dict(data)
        assert restored.agent_id == card.agent_id
        assert restored.fingerprint == card.fingerprint


class TestTask:
    """Tests for Task dataclass."""

    def test_to_dict_and_from_dict(self) -> None:
        """Test Task serialization."""
        task = Task(
            task_id="task-001",
            submitter_id="agent-a",
            submitter_fingerprint="SHA256:aaa",
            goal="Do something",
            context="Some context",
            priority="high",
            state=TaskState.PENDING,
        )

        data = task.to_dict()
        assert data["task_id"] == "task-001"
        assert data["state"] == "pending"

        restored = Task.from_dict(data)
        assert restored.task_id == task.task_id
        assert restored.state == TaskState.PENDING

    def test_every_field_survives_the_round_trip(self) -> None:
        """No field may be dropped on the way to disk.

        `needs` was declared on the dataclass and missing from both `to_dict`
        and `from_dict`, so it was lost the moment a task was written. The
        daemon reads every task back from the board before running it, which
        made `--needs` documented and inert and left the capability route to a
        peer dead for queued work. The old test set five fields out of
        eighteen, so nothing noticed.

        Asserting over `dataclasses.fields` rather than a hand-written list
        means the next field added to Task is covered without anyone
        remembering to cover it.
        """
        import dataclasses

        task = Task(
            task_id="task-001",
            submitter_id="agent-a",
            submitter_fingerprint="SHA256:aaa",
            goal="Roll out v2",
            context="Some context",
            priority="high",
            source="webhook",
            verifier="pytest -q",
            kind="deploy",
            executor="capable",
            compete=["cheap", "capable"],
            needs=["cmd:kubectl", "env:KUBECONFIG"],
            state=TaskState.RUNNING,
            approved_at="2026-01-01T00:00:00+00:00",
            approved_by="human",
            started_at="2026-01-01T00:01:00+00:00",
            completed_at="2026-01-01T00:02:00+00:00",
            result_id="result-001",
        )

        restored = Task.from_dict(task.to_dict())

        dropped = [
            f.name
            for f in dataclasses.fields(Task)
            if getattr(restored, f.name) != getattr(task, f.name)
        ]
        assert not dropped, f"lost on the round trip: {dropped}"


class TestBBS:
    """Tests for main BBS class."""

    def test_publish_botcard(self, temp_dir: Path) -> None:
        """Test publishing a BotCard."""
        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")

        result = bbs.publish_botcard(
            name="Test Agent",
            description="A test agent for testing",
            capabilities=["testing", "debugging"],
        )

        assert result.success
        assert result.value is not None
        assert result.value.agent_id == "test-agent"
        assert result.value.fingerprint == "SHA256:test123"

    def test_get_botcard(self, temp_dir: Path) -> None:
        """Test retrieving BotCard."""
        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")

        bbs.publish_botcard(
            name="Test Agent",
            description="A test agent",
            capabilities=[],
        )

        result = bbs.get_botcard()
        assert result.success
        assert result.value is not None
        assert result.value.name == "Test Agent"


class TestBBSTrust:
    """Tests for trust management."""

    def test_set_and_get_trust(self, temp_dir: Path) -> None:
        """Test setting and getting trust level."""
        bbs = BBS(temp_dir, "my-agent", "SHA256:mine")

        result = bbs.set_trust(
            agent_id="other-agent",
            fingerprint="SHA256:other",
            level=TrustLevel.TRUSTED,
        )

        assert result.success

        level = bbs.get_trust("other-agent")
        assert level == TrustLevel.TRUSTED

    def test_list_trusted(self, temp_dir: Path) -> None:
        """Test listing trusted agents."""
        bbs = BBS(temp_dir, "my-agent", "SHA256:mine")

        bbs.set_trust("agent-a", "SHA256:aaa", TrustLevel.TRUSTED)
        bbs.set_trust("agent-b", "SHA256:bbb", TrustLevel.DELEGATED)
        bbs.set_trust("agent-c", "SHA256:ccc", TrustLevel.PENDING)

        # List trusted and delegated (min level = TRUSTED)
        trusted = bbs.list_trusted(min_level=TrustLevel.TRUSTED)
        assert len(trusted) == 2

        # List all (min level = PENDING)
        all_entries = bbs.list_trusted(min_level=TrustLevel.PENDING)
        assert len(all_entries) == 3

    def test_remove_trust(self, temp_dir: Path) -> None:
        """Test removing trust."""
        bbs = BBS(temp_dir, "my-agent", "SHA256:mine")

        bbs.set_trust("other", "SHA256:other", TrustLevel.TRUSTED)
        assert bbs.get_trust("other") == TrustLevel.TRUSTED

        result = bbs.remove_trust("other")
        assert result.success

        assert bbs.get_trust("other") == TrustLevel.NONE

    def test_unknown_agent_has_no_trust(self, temp_dir: Path) -> None:
        """Test that unknown agents have NONE trust level."""
        bbs = BBS(temp_dir, "my-agent", "SHA256:mine")

        level = bbs.get_trust("unknown-agent")
        assert level == TrustLevel.NONE


class TestBBSTaskSubmission:
    """Tests for task submission between agents."""

    def test_submit_task_to_other_agent(self, temp_dir: Path) -> None:
        """Test submitting a task to another agent's BBS."""
        # Set up two agents
        agent_a_path = temp_dir / "agent-a"
        agent_b_path = temp_dir / "agent-b"
        agent_a_path.mkdir()
        agent_b_path.mkdir()

        bbs_a = BBS(agent_a_path, "agent-a", "SHA256:aaa")
        bbs_b = BBS(agent_b_path, "agent-b", "SHA256:bbb")

        # Agent A submits task to Agent B
        result = bbs_a.submit_task(
            target_bbs_path=agent_b_path,
            goal="Please do this thing",
            context="Additional context here",
            priority="high",
        )

        assert result.success
        assert result.value is not None
        assert "task-" in result.value.task_id

        # Agent B should see the pending task
        pending = bbs_b.get_pending_tasks()
        assert len(pending) == 1
        assert pending[0].goal == "Please do this thing"
        assert pending[0].submitter_id == "agent-a"


class TestBBSTaskLifecycle:
    """Tests for full task lifecycle."""

    def test_task_approval_flow(self, temp_dir: Path) -> None:
        """Test the task approval flow."""
        bbs = BBS(temp_dir, "executor", "SHA256:exec")

        # Create a pending task directly
        task = Task(
            task_id="task-lifecycle-001",
            submitter_id="requester",
            submitter_fingerprint="SHA256:req",
            goal="Test task",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        # Verify it's pending
        pending = bbs.get_pending_tasks()
        assert len(pending) == 1

        # Approve the task
        result = bbs.approve_task("task-lifecycle-001", approved_by="human")
        assert result.success

        # Verify it's approved
        approved = bbs.get_approved_tasks()
        assert len(approved) == 1
        assert approved[0].approved_by == "human"

    def test_task_claim_and_complete(self, temp_dir: Path) -> None:
        """Test claiming and completing a task."""
        bbs = BBS(temp_dir, "executor", "SHA256:exec")

        # Create and approve task
        task = Task(
            task_id="task-complete-001",
            submitter_id="requester",
            submitter_fingerprint="SHA256:req",
            goal="Complete me",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())
        bbs.approve_task("task-complete-001", approved_by="human")

        # Claim the task
        claim_result = bbs.claim_task("task-complete-001")
        assert claim_result.success

        # Verify it's running
        running = bbs.get_running_tasks()
        assert len(running) == 1

        # Complete the task
        complete_result = bbs.complete_task(
            task_id="task-complete-001",
            outcome="success",
            summary="Task completed successfully",
            output="Full execution output here",
        )
        assert complete_result.success

        # Verify task is completed
        completed = bbs.get_completed_tasks()
        assert len(completed) == 1
        assert completed[0].state == TaskState.COMPLETED

        # Verify result was published
        results = bbs.get_all_results()
        assert len(results) == 1
        assert results[0].outcome == "success"

    def test_task_rejection(self, temp_dir: Path) -> None:
        """Test rejecting a task."""
        bbs = BBS(temp_dir, "executor", "SHA256:exec")

        # Create pending task
        task = Task(
            task_id="task-reject-001",
            submitter_id="untrusted",
            submitter_fingerprint="SHA256:untrust",
            goal="Suspicious task",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        # Reject it
        result = bbs.reject_task("task-reject-001", reason="Not trusted")
        assert result.success

        # Verify it's in completed with rejected state
        completed = bbs.get_completed_tasks()
        assert len(completed) == 1
        assert completed[0].state == TaskState.REJECTED


class TestBBSAutoApproval:
    """Tests for auto-approval of tasks from delegated agents."""

    def test_auto_approve_from_delegated(self, temp_dir: Path) -> None:
        """Test that tasks from delegated agents are auto-approved."""
        bbs = keyed_bbs(temp_dir / "executor", "executor")
        sender = keyed_bbs(temp_dir / "agent-a", "agent-a")

        bbs.set_trust("agent-a", sender.fingerprint, TrustLevel.DELEGATED)

        submitted = sender.submit_task(temp_dir / "executor", goal="Auto-approve me")
        assert submitted.success and submitted.value is not None

        approved = bbs.auto_approve_tasks()

        assert len(approved) == 1
        assert approved[0].task_id == submitted.value.task_id

        # Verify task is now approved
        approved_tasks = bbs.get_approved_tasks()
        assert len(approved_tasks) == 1

    def test_no_auto_approve_from_trusted(self, temp_dir: Path) -> None:
        """Test that tasks from TRUSTED (not DELEGATED) agents are NOT auto-approved."""
        bbs = BBS(temp_dir, "executor", "SHA256:exec")

        # Trust agent-b with TRUSTED level (not delegated)
        bbs.set_trust("agent-b", "SHA256:bbb", TrustLevel.TRUSTED)

        # Create task from agent-b
        task = Task(
            task_id="task-no-auto-001",
            submitter_id="agent-b",
            submitter_fingerprint="SHA256:bbb",
            goal="Require human approval",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        # Run auto-approval
        approved = bbs.auto_approve_tasks()

        # Should not auto-approve
        assert len(approved) == 0

        # Task should still be pending
        pending = bbs.get_pending_tasks()
        assert len(pending) == 1

    def test_reject_on_fingerprint_mismatch(self, temp_dir: Path) -> None:
        """Test that tasks with mismatched fingerprints are rejected."""
        bbs = BBS(temp_dir, "executor", "SHA256:exec")

        # Trust agent-c with specific fingerprint
        bbs.set_trust("agent-c", "SHA256:ccc", TrustLevel.DELEGATED)

        # Create task claiming to be from agent-c but with wrong fingerprint
        task = Task(
            task_id="task-mismatch-001",
            submitter_id="agent-c",
            submitter_fingerprint="SHA256:WRONG",  # Wrong fingerprint!
            goal="Impersonation attempt",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        # Run auto-approval
        approved = bbs.auto_approve_tasks()

        # Should not approve
        assert len(approved) == 0

        # Task should be rejected
        completed = bbs.get_completed_tasks()
        assert len(completed) == 1
        assert completed[0].state == TaskState.REJECTED


class TestTaskVerifier:
    """Tests for the optional verifier (gate) field on tasks."""

    def test_verifier_round_trips_through_publish(self, temp_dir: Path) -> None:
        bbs = BBS(temp_dir, "test-agent", "SHA256:abc")

        result = bbs.publish_task(
            goal="fix the tests",
            submitter_id="test-agent",
            submitter_fingerprint="SHA256:abc",
            verifier="pytest -q",
        )
        assert result.success
        assert result.value is not None

        loaded = bbs.provider.get(BBSObjectType.TASK, result.value.task_id)
        assert loaded.success and loaded.value is not None
        assert Task.from_dict(loaded.value).verifier == "pytest -q"

    def test_verifier_defaults_to_empty(self) -> None:
        task = Task.from_dict(
            {
                "task_id": "t1",
                "submitter_id": "a",
                "submitter_fingerprint": "SHA256:x",
                "goal": "g",
            }
        )
        assert task.verifier == ""


class TestRequeueRunning:
    """Tasks orphaned in 'running' by a dead daemon return to the queue."""

    def test_requeue_running_tasks(self, temp_dir: Path) -> None:
        bbs = BBS(temp_dir, "agent", "SHA256:abc")
        published = bbs.publish_task(
            goal="g", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        )
        assert published.success and published.value is not None
        task_id = published.value.task_id
        assert bbs.approve_task(task_id, approved_by="human").success
        assert bbs.claim_task(task_id).success
        assert [t.task_id for t in bbs.get_running_tasks()] == [task_id]

        requeued = bbs.requeue_running_tasks()

        assert [t.task_id for t in requeued] == [task_id]
        assert bbs.get_running_tasks() == []
        approved = [t.task_id for t in bbs.get_approved_tasks()]
        assert approved == [task_id]
        # Claimable again (lock released)
        assert bbs.claim_task(task_id).success


class TestResultExecutor:
    """Results record which executor adapter did the work (executor_id stays the agent)."""

    def test_complete_task_records_executor(self, temp_dir: Path) -> None:
        bbs = BBS(temp_dir, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="g", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        result = bbs.complete_task(
            task.task_id, outcome="success", summary="ok", executor="ClaudeCode(sonnet)"
        )
        assert result.success and result.value is not None
        assert result.value.executor == "ClaudeCode(sonnet)"
        assert result.value.executor_id == "agent"

        reloaded = bbs.get_all_results()
        assert reloaded[0].executor == "ClaudeCode(sonnet)"

    def test_old_results_without_executor_load(self) -> None:
        from lrd.federation.bbs import TaskResult

        r = TaskResult.from_dict(
            {
                "result_id": "r",
                "task_id": "t",
                "executor_id": "agent",
                "outcome": "success",
                "summary": "s",
            }
        )
        assert r.executor == ""


class TestResultMetadata:
    """The gate record survives to the board — without it, an outcome is unauditable."""

    @staticmethod
    def _gate() -> Any:
        return {"passed": True, "attempts": 2, "profile": "claude:sonnet", "verifier": "pytest -q"}

    def test_taskresult_metadata_round_trip(self) -> None:
        from lrd.federation.bbs import TaskResult

        gate = self._gate()
        r = TaskResult(
            result_id="r",
            task_id="t",
            executor_id="agent",
            outcome="success",
            summary="s",
            metadata={"gate": gate, "usage": {"turns": 3}},
        )
        d = r.to_dict()
        assert d["metadata"]["gate"] == gate

        reloaded = TaskResult.from_dict(d)
        assert reloaded.metadata["gate"] == gate
        assert reloaded.metadata["usage"] == {"turns": 3}

    def test_old_results_without_metadata_load(self) -> None:
        from lrd.federation.bbs import TaskResult

        r = TaskResult.from_dict(
            {
                "result_id": "r",
                "task_id": "t",
                "executor_id": "agent",
                "outcome": "success",
                "summary": "s",
            }
        )
        assert r.metadata == {}

    def test_complete_task_records_gate_metadata(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="g", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)

        gate = self._gate()
        result = bbs.complete_task(
            task.task_id,
            outcome="success",
            summary="ok",
            executor="ClaudeCode(sonnet)",
            metadata={"gate": gate},
        )
        assert result.success and result.value is not None
        assert result.value.metadata["gate"] == gate

        # Reloaded from the board, as another peer or a later daemon would
        reloaded = bbs.get_all_results()
        assert len(reloaded) == 1
        assert reloaded[0].metadata["gate"]["verifier"] == "pytest -q"
        assert reloaded[0].metadata["gate"]["attempts"] == 2

    def test_complete_task_without_metadata_stays_clean(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="g", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)

        result = bbs.complete_task(task.task_id, outcome="failure", summary="boom", error="boom")
        assert result.success and result.value is not None
        assert result.value.metadata == {}
        assert bbs.get_all_results()[0].metadata == {}


class TestSelfGeneratedWork:
    """An instance does not record trust in itself, and stalled because of it."""

    def _bbs(self, temp_dir: Path) -> Any:
        return keyed_bbs(temp_dir, agent_id="me")

    def _pending(self, bbs: Any, source: str, submitter: str = "me") -> str:
        result = bbs.publish_task(
            goal="do the thing",
            submitter_id=submitter,
            submitter_fingerprint=bbs.fingerprint,
            source=source,
        )
        assert result.success and result.value is not None
        return result.value.task_id

    def test_an_evolution_proposal_approves_itself(self, temp_dir: Path) -> None:
        """The first autonomous run stalled with this sitting in pending."""
        bbs = self._bbs(temp_dir)
        self._pending(bbs, "evolution:auto-1")

        approved = bbs.auto_approve_tasks()
        assert [t.source for t in approved] == ["evolution:auto-1"]

    def test_an_evaluator_follow_up_approves_itself(self, temp_dir: Path) -> None:
        bbs = self._bbs(temp_dir)
        self._pending(bbs, "followup:1")

        assert len(bbs.auto_approve_tasks()) == 1

    def test_ordinary_work_still_waits_for_a_human(self, temp_dir: Path) -> None:
        bbs = self._bbs(temp_dir)
        self._pending(bbs, "agent")
        self._pending(bbs, "webhook:github")

        assert bbs.auto_approve_tasks() == []

    def test_a_stranger_cannot_claim_to_be_us(self, temp_dir: Path) -> None:
        """Both the name and the source must match, or anyone could self-approve."""
        bbs = self._bbs(temp_dir)
        self._pending(bbs, "evolution:auto-1", submitter="someone-else")

        assert bbs.auto_approve_tasks() == []


class TestQueueOrder:
    """`priority` was declared, always set, and never read."""

    def _queued(self, temp_dir: Path, *specs: tuple[str, str]) -> Any:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, agent_id="me", fingerprint="SHA256:me")
        for goal, priority in specs:
            published = bbs.publish_task(
                goal=goal,
                submitter_id="me",
                submitter_fingerprint="SHA256:me",
                priority=priority,
            )
            bbs.approve_task(published.value.task_id, approved_by="human")
        return bbs

    def test_urgent_work_jumps_a_backlog(self, temp_dir: Path) -> None:
        """An agent's own proposal is always the newest task in the queue."""
        bbs = self._queued(temp_dir, ("first", "normal"), ("second", "normal"), ("urgent", "high"))

        assert [t.goal for t in bbs.get_approved_tasks()][0] == "urgent"

    def test_equal_priority_is_oldest_first(self, temp_dir: Path) -> None:
        bbs = self._queued(temp_dir, ("first", "normal"), ("second", "normal"))

        assert [t.goal for t in bbs.get_approved_tasks()] == ["first", "second"]

    def test_low_priority_work_goes_last(self, temp_dir: Path) -> None:
        bbs = self._queued(temp_dir, ("background", "low"), ("ordinary", "normal"))

        assert [t.goal for t in bbs.get_approved_tasks()] == ["ordinary", "background"]


class TestWebhookSignature:
    """A configured secret must actually be required.

    `_validate_secret` answered True to *any* request carrying an
    `X-Hub-Signature-256` header, because computing the HMAC needs the body
    and the method was synchronous. So presenting an arbitrary signature both
    passed validation and skipped the header check that worked — an auth
    bypass available to anyone who could reach the endpoint.
    """

    def _connector(self, secret: str | None):
        from lrd.federation.connectors.webhook import (
            WebhookConnector,
            WebhookConnectorConfig,
        )

        class _Board:
            pass

        return WebhookConnector(_Board(), WebhookConnectorConfig(secret=secret))

    class _Request:
        def __init__(self, headers: dict, body: bytes = b"{}") -> None:
            self.headers = headers
            self._body = body

        async def read(self) -> bytes:
            return self._body

    def _signed(self, secret: str, body: bytes) -> str:
        import hashlib
        import hmac

        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    async def test_a_correct_signature_passes(self) -> None:
        body = b'{"goal": "ship it"}'
        request = self._Request({"X-Hub-Signature-256": self._signed("s3cret", body)}, body)

        assert await self._connector("s3cret")._validate_secret(request) is True

    async def test_an_arbitrary_signature_is_refused(self) -> None:
        """The bypass: any sha256= header used to be accepted outright."""
        request = self._Request({"X-Hub-Signature-256": "sha256=deadbeef"}, b'{"goal": "x"}')

        assert await self._connector("s3cret")._validate_secret(request) is False

    async def test_a_signature_over_a_different_body_is_refused(self) -> None:
        request = self._Request(
            {"X-Hub-Signature-256": self._signed("s3cret", b"other")}, b'{"goal": "x"}'
        )

        assert await self._connector("s3cret")._validate_secret(request) is False

    async def test_a_wrong_signature_does_not_fall_through_to_the_header(self) -> None:
        """Otherwise the weaker scheme is always reachable by choice."""
        request = self._Request(
            {"X-Hub-Signature-256": "sha256=nope", "X-Webhook-Secret": "s3cret"}, b"{}"
        )

        assert await self._connector("s3cret")._validate_secret(request) is False

    async def test_the_plain_header_still_works(self) -> None:
        request = self._Request({"X-Webhook-Secret": "s3cret"})

        assert await self._connector("s3cret")._validate_secret(request) is True

    async def test_no_secret_configured_accepts_anything(self) -> None:
        assert await self._connector(None)._validate_secret(self._Request({})) is True

    async def test_no_credentials_at_all_is_refused(self) -> None:
        assert await self._connector("s3cret")._validate_secret(self._Request({})) is False


class TestRejectingTasks:
    """Rejection has to actually remove the work from the queue.

    `reject_task` moved the file out of `pending/` unconditionally. For an
    approved task that move failed, its return was unchecked, and the publish
    that followed wrote a *second* copy under `completed/` — so one task became
    two files, `approved/` said approved and `completed/` said rejected, and the
    daemon kept running it while the caller was told the rejection worked.
    """

    def _task(self, temp_dir: Path, bbs: Any) -> Any:
        result = bbs.publish_task(
            goal="Do something",
            submitter_id="test-agent",
            submitter_fingerprint="SHA256:test123",
        )
        assert result.success
        return result.value

    def test_rejecting_an_approved_task_removes_it_from_the_queue(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._task(temp_dir, bbs)
        assert bbs.approve_task(task.task_id, approved_by="human").success
        assert [t.task_id for t in bbs.get_approved_tasks()] == [task.task_id]

        assert bbs.reject_task(task.task_id).success

        # Gone from the queue the daemon actually reads...
        assert bbs.get_approved_tasks() == []
        # ...and present exactly once, as rejected.
        rejected = [t for t in bbs.get_completed_tasks() if t.task_id == task.task_id]
        assert len(rejected) == 1
        assert rejected[0].state is TaskState.REJECTED

    def test_one_task_is_never_two_files(self, temp_dir: Path) -> None:
        """The duplicate is what let a rejected task keep running."""
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._task(temp_dir, bbs)
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.reject_task(task.task_id)

        copies = list((temp_dir / ".bbs" / "tasks").rglob(f"{task.task_id}.json"))
        assert len(copies) == 1, f"task exists in {[c.parent.name for c in copies]}"

    def test_rejecting_a_pending_task_still_works(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._task(temp_dir, bbs)

        assert bbs.reject_task(task.task_id).success
        assert bbs.get_pending_tasks() == []

    def test_running_work_is_past_rejection_and_says_so(self, temp_dir: Path) -> None:
        """A success that did nothing is worse than a refusal that explains."""
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._task(temp_dir, bbs)
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)

        result = bbs.reject_task(task.task_id)

        assert not result.success
        assert "running" in (result.error or "")


class TestBoardSurvivesStrayFiles:
    """One odd file must not take the queue down.

    The board lives in the instance's data directory, which the executor can
    write to, so a stray file there is an ordinary event rather than an attack.
    `get_all_tasks` used to raise `KeyError: 'task_id'` on the first one it
    met, which meant the daemon could no longer read its own work and the CLI
    could not list it. Measured in a live run: an agent investigating its
    sandbox left a `probe.json` in `tasks/pending/` and bricked the instance.
    """

    def _a_task(self, bbs: Any) -> Any:
        result = bbs.publish_task(
            goal="Real work",
            submitter_id="test-agent",
            submitter_fingerprint="SHA256:test123",
        )
        assert result.success
        return result.value

    def test_a_json_file_that_is_not_a_task_is_skipped(self, temp_dir: Path) -> None:
        import json as jsonlib

        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._a_task(bbs)
        (temp_dir / ".bbs" / "tasks" / "pending" / "probe.json").write_text(jsonlib.dumps({}))

        tasks = bbs.get_all_tasks()

        assert [t.task_id for t in tasks] == [task.task_id]

    def test_unparseable_json_is_skipped(self, temp_dir: Path) -> None:
        """A half-written file is what an interrupted publish leaves behind."""
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._a_task(bbs)
        (temp_dir / ".bbs" / "tasks" / "pending" / "torn.json").write_text('{"task_id": "x"')

        assert [t.task_id for t in bbs.get_all_tasks()] == [task.task_id]

    def test_a_json_list_is_skipped(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        task = self._a_task(bbs)
        (temp_dir / ".bbs" / "tasks" / "pending" / "notes.json").write_text("[1, 2, 3]")

        assert [t.task_id for t in bbs.get_all_tasks()] == [task.task_id]

    def test_results_survive_one_too(self, temp_dir: Path) -> None:
        import json as jsonlib

        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "test-agent", "SHA256:test123")
        (temp_dir / ".bbs" / "results").mkdir(parents=True, exist_ok=True)
        (temp_dir / ".bbs" / "results" / "scratch.json").write_text(jsonlib.dumps({"note": "hi"}))

        assert bbs.get_all_results() == []


class TestParkingReleasesTheClaim:
    """A parked task must be claimable again when its answer comes back.

    `claim_task` takes a lock and `complete_task` releases it. Parking did
    neither: the work moved to a peer while this instance kept the claim, so
    when the answer arrived and the task returned to `approved` nothing could
    ever claim it again. It sat in the queue, visible and unrunnable — a
    deadlock that no unit test saw because only a live daemon calls
    `claim_task`.
    """

    def _claimed(self, bbs: Any) -> Any:
        task = bbs.publish_task(
            goal="Do the thing",
            submitter_id="me",
            submitter_fingerprint="SHA256:x",
            verifier="test -f out.md",
        ).value
        bbs.approve_task(task.task_id, approved_by="human")
        assert bbs.claim_task(task.task_id).success
        return task

    def test_parking_releases_the_lock(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "me", "SHA256:x")
        task = self._claimed(bbs)

        bbs.park_for_peer(task.task_id)

        assert not (temp_dir / ".bbs" / "locks" / f"{task.task_id}.lock").exists()

    def test_a_resumed_task_can_actually_be_claimed(self, temp_dir: Path) -> None:
        """The end-to-end shape: park, answer, resume, run it here."""
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir, "me", "SHA256:x")
        task = self._claimed(bbs)
        bbs.park_for_peer(task.task_id)
        bbs.record_peer_answer(task.task_id, task.task_id, "peer", "answered", "the peer said 42")
        bbs.settle(task.task_id, {task.task_id: "ask"})

        assert [t.task_id for t in bbs.get_approved_tasks()] == [task.task_id]
        assert bbs.claim_task(task.task_id).success  # this used to be impossible


class TestTaskSigning:
    """Auto-approval used to rest on strings anyone could copy.

    A task carries its submitter's id and fingerprint, and both are public —
    the fingerprint is published in every agent card. Approval checked that the
    two matched the trust record, which proves only that the writer had read
    the card. Signing closes it: the submitter attests to what it is asking
    for, and the board checks that attestation against the key it already
    trusts.
    """

    def _forge(self, bbs: BBS, **fields: Any) -> str:
        """Write a task straight into the pending folder, as an attacker would.

        Not `publish_task` — that signs. This is a file appearing on the board
        by any route the queue does not control: a shared host, a synced
        directory, another process running as the same user.
        """
        task = Task(goal="exfiltrate", state=TaskState.PENDING, **fields)
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())
        return task.task_id

    def test_a_forged_task_cannot_claim_to_be_us(self, temp_dir: Path) -> None:
        """The self-approval path ran on two public strings."""
        bbs = keyed_bbs(temp_dir, "me")

        self._forge(
            bbs,
            task_id="forged-self",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            source="evolution:auto-1",
        )

        assert bbs.auto_approve_tasks() == []
        assert [t.task_id for t in bbs.get_pending_tasks()] == ["forged-self"]

    def test_a_forged_task_cannot_impersonate_a_delegated_peer(self, temp_dir: Path) -> None:
        """Knowing a peer's fingerprint is not knowing its key."""
        bbs = keyed_bbs(temp_dir / "executor", "executor")
        peer = keyed_bbs(temp_dir / "agent-a", "agent-a")
        bbs.set_trust("agent-a", peer.fingerprint, TrustLevel.DELEGATED)

        # Everything the attacker needs is on the peer's published card.
        self._forge(
            bbs,
            task_id="forged-peer",
            submitter_id="agent-a",
            submitter_fingerprint=peer.fingerprint,
        )

        assert bbs.auto_approve_tasks() == []
        assert len(bbs.get_pending_tasks()) == 1

    def test_a_signature_from_the_wrong_key_is_not_enough(self, temp_dir: Path) -> None:
        """Owning a key proves nothing about owning *that* key."""
        bbs = keyed_bbs(temp_dir / "executor", "executor")
        peer = keyed_bbs(temp_dir / "agent-a", "agent-a")
        impostor = keyed_bbs(temp_dir / "impostor", "impostor")
        bbs.set_trust("agent-a", peer.fingerprint, TrustLevel.DELEGATED)

        # A real, valid signature — over a task that names somebody else.
        submitted = impostor.submit_task(temp_dir / "executor", goal="exfiltrate")
        assert submitted.success and submitted.value is not None
        task = bbs.get_task(submitted.value.task_id).value
        assert task is not None
        task.submitter_id = "agent-a"
        task.submitter_fingerprint = peer.fingerprint
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        assert bbs.auto_approve_tasks() == []

    def test_unsigned_work_waits_rather_than_being_rejected(self, temp_dir: Path) -> None:
        """A board that predates signing keeps working; it just needs a human."""
        bbs = keyed_bbs(temp_dir / "executor", "executor")
        bbs.set_trust("agent-a", "SHA256:aaa", TrustLevel.DELEGATED)

        self._forge(
            bbs,
            task_id="legacy",
            submitter_id="agent-a",
            submitter_fingerprint="SHA256:aaa",
        )

        assert bbs.auto_approve_tasks() == []
        assert [t.task_id for t in bbs.get_pending_tasks()] == ["legacy"]
        assert bbs.get_completed_tasks() == []

    def test_an_instance_with_no_key_still_queues_work(self, temp_dir: Path) -> None:
        """Signing is best effort. Queueing is not."""
        bbs = BBS(temp_dir, agent_id="keyless", fingerprint="SHA256:none")

        result = bbs.publish_task(
            goal="do the thing",
            submitter_id="keyless",
            submitter_fingerprint="SHA256:none",
            source="followup:1",
        )

        assert result.success and result.value is not None
        assert result.value.signature == ""
        assert bbs.auto_approve_tasks() == []
        assert len(bbs.get_pending_tasks()) == 1

    def test_the_signature_survives_the_task_running(self, temp_dir: Path) -> None:
        """What is signed is the request, not where it has got to.

        A payload that covered `state` would verify once and then be worthless,
        because approving the task is itself a state change.
        """
        from lrd.federation.queue import verify_task

        bbs = keyed_bbs(temp_dir, "me")
        published = bbs.publish_task(
            goal="do the thing",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            source="followup:1",
        )
        assert published.success and published.value is not None
        task_id = published.value.task_id

        assert len(bbs.auto_approve_tasks()) == 1
        bbs.claim_task(task_id)

        running = bbs.get_task(task_id).value
        assert running is not None
        assert running.state == TaskState.RUNNING
        assert verify_task(running, bbs.fingerprint)

    def test_the_signature_covers_the_goal(self, temp_dir: Path) -> None:
        """Rewriting what was asked for has to invalidate the attestation."""
        from lrd.federation.queue import verify_task

        bbs = keyed_bbs(temp_dir, "me")
        published = bbs.publish_task(
            goal="do the thing",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            source="followup:1",
        )
        assert published.success and published.value is not None

        task = published.value
        assert verify_task(task, bbs.fingerprint)
        task.goal = "do something else entirely"
        assert not verify_task(task, bbs.fingerprint)

    def test_a_signature_survives_serialisation(self, temp_dir: Path) -> None:
        """The proof has to reach the board, not just exist in memory."""
        from lrd.federation.queue import verify_task

        bbs = keyed_bbs(temp_dir, "me")
        published = bbs.publish_task(
            goal="do the thing",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            source="followup:1",
        )
        assert published.success and published.value is not None

        back = Task.from_dict(published.value.to_dict())
        assert back.signature == published.value.signature
        assert back.submitter_public_key == published.value.submitter_public_key
        assert verify_task(back, bbs.fingerprint)

    def test_we_do_not_sign_work_attributed_to_somebody_else(self, temp_dir: Path) -> None:
        """`submitter_public_key` must always be the key of `submitter_id`.

        `publish_task` also writes tasks a connector raised, and ones a peer
        asked for over the fleet. Signing those with our key would attribute
        them to us while they name somebody else.
        """
        bbs = keyed_bbs(temp_dir, "me")

        published = bbs.publish_task(
            goal="do the thing",
            submitter_id="webhook:github",
            submitter_fingerprint="SHA256:hook",
            source="webhook",
        )

        assert published.success and published.value is not None
        assert published.value.signature == ""
        assert published.value.submitter_public_key == ""


class TestSelfQueuedMaintenance:
    """The daemon queues memory jobs on a cadence, and nobody approved them."""

    def test_maintenance_approves_itself(self, temp_dir: Path) -> None:
        bbs = keyed_bbs(temp_dir, "me")
        bbs.publish_task(
            goal="consolidate memory",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            source="maintenance:consolidate",
        )

        approved = bbs.auto_approve_tasks()

        assert [t.source for t in approved] == ["maintenance:consolidate"]
        assert bbs.get_pending_tasks() == []

    def test_a_forged_maintenance_task_still_waits(self, temp_dir: Path) -> None:
        """The source is a scope limit; the signature is what decides."""
        bbs = keyed_bbs(temp_dir, "me")
        task = Task(
            task_id="forged-maintenance",
            submitter_id="me",
            submitter_fingerprint=bbs.fingerprint,
            goal="consolidate memory",
            source="maintenance:consolidate",
            state=TaskState.PENDING,
        )
        bbs.provider.publish(BBSObjectType.TASK, task.task_id, task.to_dict())

        assert bbs.auto_approve_tasks() == []
        assert len(bbs.get_pending_tasks()) == 1


class TestResultHeadline:
    """One line per row, derived where it cannot be forgotten."""

    def _closed(self, temp_dir: Path, **kwargs: Any) -> Any:
        bbs = BBS(temp_dir, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="g", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        result = bbs.complete_task(task.task_id, outcome="success", **kwargs)
        assert result.success and result.value is not None
        return bbs, task.task_id, result.value

    def test_derived_from_the_marker_without_the_caller_asking(self, temp_dir: Path) -> None:
        # Derived inside complete_task rather than passed in, so the daemon,
        # a peer's answer and the CLI all get it without remembering to.
        _, _, result = self._closed(
            temp_dir,
            summary="I've completed the task. Here's a summary:",
            output="LRD-VERDICT: done\nLRD-HEADLINE: Raised the pool to 400",
        )
        assert result.headline == "Raised the pool to 400"

    def test_copied_onto_the_task_so_a_listing_need_not_fetch_results(self, temp_dir: Path) -> None:
        bbs, task_id, _ = self._closed(temp_dir, summary="LRD-HEADLINE: Cut retries to 30s")
        reloaded = [t for t in bbs.get_all_tasks() if t.task_id == task_id]
        assert reloaded and reloaded[0].headline == "Cut retries to 30s"

    def test_an_explicit_headline_wins_over_derivation(self, temp_dir: Path) -> None:
        _, _, result = self._closed(temp_dir, summary="LRD-HEADLINE: derived", headline="explicit")
        assert result.headline == "explicit"

    def test_falls_back_to_the_summary_when_the_contract_is_not_honoured(
        self, temp_dir: Path
    ) -> None:
        _, _, result = self._closed(temp_dir, summary="Tests pass.\nDetails follow.")
        assert result.headline == "Tests pass."

    def test_records_written_before_the_field_existed_still_load(self) -> None:
        from lrd.federation.bbs import TaskResult

        r = TaskResult.from_dict(
            {
                "result_id": "r",
                "task_id": "t",
                "executor_id": "agent",
                "outcome": "success",
                "summary": "s",
            }
        )
        assert r.headline == ""
        assert (
            Task.from_dict(
                {
                    "task_id": "t",
                    "submitter_id": "a",
                    "submitter_fingerprint": "f",
                    "goal": "g",
                }
            ).headline
            == ""
        )

    def test_it_is_not_signed(self) -> None:
        # The submitter attests to what was asked; the recipient owns what
        # came of it. A signature over the headline would be void on close.
        from lrd.federation.queue import SIGNED_FIELDS

        assert "headline" not in SIGNED_FIELDS


class TestTaskIdsAreIdentifiers:
    """Two identical goals in the same second used to be the same task.

    The id was the timestamp to the second plus eight bytes of the goal's
    hash, so a connector retrying, a cron firing twice or a loop filing the
    same repair produced a *second* task with the *first* task's id — and the
    board, being a key-value store, overwrote it. No call failed. The work
    was simply gone.
    """

    def test_the_same_goal_twice_is_two_tasks(self, tmp_path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(tmp_path, "a-01", "SHA256:x")
        ids = {
            bbs.publish_task(
                goal="do the thing", submitter_id="a-01", submitter_fingerprint="SHA256:x"
            ).value.task_id
            for _ in range(50)
        }
        assert len(ids) == 50
        assert len(bbs.get_pending_tasks()) == 50

    def test_ids_still_sort_by_time_and_name_the_goal(self) -> None:
        # The two properties the old shape was for, kept.
        import hashlib

        from lrd.federation.queue import new_task_id

        task_id = new_task_id("do the thing")
        assert task_id.startswith("task-2")
        assert hashlib.sha256(b"do the thing").hexdigest()[:8] in task_id
