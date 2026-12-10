"""Tests for the daemon's gate step (execute → verify → bounded retry)."""

from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult
from lrd.federation.bbs import Task
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


class GateFakeExecutor(Executor):
    """Records calls; optionally creates a file on the Nth attempt."""

    def __init__(self, create_file_on_attempt: int | None = None):
        super().__init__()
        self.goals: list[str] = []
        self.task_ids: list[str] = []
        self.board_ids: list[str] = []
        self.create_file_on_attempt = create_file_on_attempt

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        self.goals.append(goal)
        self.task_ids.append(task_id)
        self.board_ids.append(kwargs.get("board_task_id", ""))
        if self.create_file_on_attempt == len(self.goals):
            (work_dir / "done.txt").write_text("ok")
        return ExecutorResult(task_id=task_id, outcome="success", summary="did it")


def _task(goal: str = "do the thing", verifier: str = "") -> Task:
    return Task(
        task_id="t-gate",
        submitter_id="test",
        submitter_fingerprint="SHA256:x",
        goal=goal,
        verifier=verifier,
    )


def _daemon(tmp: Path, executor: Executor, retries: int = 1) -> AgentDaemon:
    daemon = AgentDaemon(tmp / "data", DaemonConfig(max_gate_retries=retries))
    daemon._pool.register("fake", executor)
    daemon._pool.default = "fake"
    return daemon


class TestExecuteWithGate:
    async def test_no_verifier_executes_once(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake)

        result = await daemon._execute_with_gate(_task(), temp_dir, "", [])

        assert result.is_success()
        assert len(fake.goals) == 1
        assert "gate" not in result.metadata

    async def test_passing_verifier_annotates_result(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake)

        result = await daemon._execute_with_gate(_task(verifier="true"), temp_dir, "", [])

        assert result.is_success()
        assert result.metadata["gate"]["passed"] is True
        assert result.metadata["gate"]["attempts"] == 1
        # which profile actually cleared it, for an escalation plan
        assert result.metadata["gate"]["profile"]
        assert len(fake.goals) == 1

    async def test_failing_verifier_retries_with_feedback_then_fails(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake, retries=1)

        result = await daemon._execute_with_gate(_task(verifier="false"), temp_dir, "", [])

        assert result.is_failure()
        assert result.metadata["gate"]["passed"] is False
        assert result.metadata["gate"]["attempts"] == 2
        assert len(fake.goals) == 2
        # Retry carries feedback and a distinct task id
        assert "failed verification" in fake.goals[1]
        assert fake.task_ids == ["t-gate", "t-gate-r1"]
        assert fake.board_ids == ["t-gate", "t-gate"]  # LRD_TASK_ID names the board task

    async def test_verifier_passing_on_retry_succeeds(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor(create_file_on_attempt=2)
        daemon = _daemon(temp_dir, fake, retries=2)

        result = await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"), temp_dir, "", []
        )

        assert result.is_success()
        assert result.metadata["gate"]["passed"] is True
        assert result.metadata["gate"]["attempts"] == 2
        assert len(fake.goals) == 2


class TestGateRecordSurvivesToTheBoard:
    """The daemon passes the gate record onto the BBS result, so a completed
    task can be audited (which verifier, how many attempts) without
    re-running anything."""

    async def test_gate_record_lands_on_the_result(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        fake = GateFakeExecutor(create_file_on_attempt=2)
        daemon = _daemon(temp_dir, fake, retries=1)
        daemon.config.enable_evaluation = False
        bbs = BBS(temp_dir / "bbs", "agent", "SHA256:abc")
        daemon._bbs = bbs

        task = bbs.publish_task(
            goal="do the thing",
            submitter_id="agent",
            submitter_fingerprint="SHA256:abc",
            verifier="test -f done.txt",
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)

        work_dir = temp_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        result = await daemon._execute_with_gate(task, work_dir, "", [])
        await daemon._process_result(task, result, None, profile="fake")

        results = bbs.get_all_results()
        assert len(results) == 1
        assert results[0].outcome == "success"
        gate = results[0].metadata["gate"]
        assert gate["passed"] is True
        assert gate["attempts"] == 2
        assert gate["verifier"] == "test -f done.txt"

    async def test_failed_gate_lands_on_the_result_as_failure(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake, retries=1)
        daemon.config.enable_evaluation = False
        bbs = BBS(temp_dir / "bbs", "agent", "SHA256:abc")
        daemon._bbs = bbs

        task = bbs.publish_task(
            goal="do the thing",
            submitter_id="agent",
            submitter_fingerprint="SHA256:abc",
            verifier="false",
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)

        work_dir = temp_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        result = await daemon._execute_with_gate(task, work_dir, "", [])
        await daemon._process_result(task, result, None, profile="fake")

        results = bbs.get_all_results()
        assert len(results) == 1
        assert results[0].outcome == "failure"
        gate = results[0].metadata["gate"]
        assert gate["passed"] is False
        assert gate["attempts"] == 2


class StagingFakeExecutor(Executor):
    """A harness that discovers skills, so the daemon should stage them."""

    skills_layout = ".claude/skills"

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        self.kwargs = kwargs
        return ExecutorResult(task_id=task_id, outcome="success", summary="ok")


def _skill(data_path: Path, name: str, needs: str = "") -> None:
    path = data_path / "skills" / "domain" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    extras = f"metadata:\n  lrd-needs: {needs}\n" if needs else ""
    path.write_text(f"---\nname: {name}\ndescription: Does {name}.\n{extras}---\nBody.\n")


class TestSkillStaging:
    """A run sees the skills this instance can actually run, and only those."""

    async def test_usable_skills_are_staged_and_granted(self, temp_dir: Path) -> None:
        data_path = temp_dir / "data"
        _skill(data_path, "gitty", needs="cmd:git")
        _skill(data_path, "plain")
        fake = StagingFakeExecutor()
        daemon = _daemon(temp_dir, fake)

        await daemon._execute_with_gate(_task(), temp_dir, "", [], "fake")

        stage = Path(fake.kwargs["skills_stage"])
        assert sorted(p.parent.name for p in stage.rglob("SKILL.md")) == ["gitty", "plain"]
        # Granted to the run as a directory too, so the harness may read it
        assert str(stage) in fake.kwargs["add_dirs"]
        # ...and outside the working directory, which may be a managed repo
        assert stage.resolve() not in temp_dir.resolve().parents
        assert not (temp_dir / ".claude").exists()

    async def test_unrunnable_skill_is_withheld_and_recorded(self, temp_dir: Path) -> None:
        data_path = temp_dir / "data"
        _skill(data_path, "k8s", needs="cmd:kubectl-nope-xyz")
        _skill(data_path, "plain")
        fake = StagingFakeExecutor()
        daemon = _daemon(temp_dir, fake)

        await daemon._execute_with_gate(_task(), temp_dir, "", [], "fake")

        stage = Path(fake.kwargs["skills_stage"])
        assert [p.parent.name for p in stage.rglob("SKILL.md")] == ["plain"]

        from lrd.runtime.audit import read_events

        withheld = read_events(data_path, "skill_withheld")
        assert [(e["skill"], e["missing"]) for e in withheld] == [("k8s", ["cmd:kubectl-nope-xyz"])]

    async def test_declared_capability_makes_a_skill_runnable(self, temp_dir: Path) -> None:
        data_path = temp_dir / "data"
        _skill(data_path, "audit", needs="cluster:prod")
        fake = StagingFakeExecutor()
        daemon = AgentDaemon(data_path, DaemonConfig(capabilities=["cluster:prod"]))
        daemon._pool.register("fake", fake)

        await daemon._execute_with_gate(_task(), temp_dir, "", [], "fake")

        stage = Path(fake.kwargs["skills_stage"])
        assert [p.parent.name for p in stage.rglob("SKILL.md")] == ["audit"]

    async def test_harness_without_discovery_gets_no_stage(self, temp_dir: Path) -> None:
        """The prompt index carries skills for adapters that cannot discover them."""
        _skill(temp_dir / "data", "plain")
        fake = GateFakeExecutor()  # skills_layout is None
        daemon = _daemon(temp_dir, fake)

        result = await daemon._execute_with_gate(_task(), temp_dir, "", [], "fake")

        assert result.is_success()
        assert not (temp_dir / "data" / "workspace" / "skills-stage").exists()


class EscalatingFake(Executor):
    """Fails until a named profile takes a turn, then succeeds."""

    def __init__(self, name: str, succeeds: bool) -> None:
        self.name_ = name
        self.succeeds = succeeds
        self.calls = 0

    @property
    def name(self) -> str:
        return self.name_

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.calls += 1
        if self.succeeds:
            (work_dir / "done.txt").write_text("ok")
        return ExecutorResult(task_id=task_id, outcome="success", summary="ran")


class TestEscalation:
    """The one decision whose context carries state: an attempt already failed."""

    def _pair(self, tmp: Path) -> tuple[AgentDaemon, EscalatingFake, EscalatingFake]:
        cheap, capable = EscalatingFake("cheap", False), EscalatingFake("capable", True)
        daemon = AgentDaemon(tmp / "data", DaemonConfig(max_gate_retries=1))
        daemon._pool.register("cheap", cheap)
        daemon._pool.register("capable", capable)
        daemon._pool.default = "cheap"
        return daemon, cheap, capable

    async def test_a_plan_sends_the_retry_to_a_different_profile(self, temp_dir: Path) -> None:
        daemon, cheap, capable = self._pair(temp_dir)

        result = await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"),
            temp_dir,
            "",
            [],
            "cheap",
            plan=["cheap", "capable"],
        )

        assert result.is_success()
        assert (cheap.calls, capable.calls) == (1, 1)
        assert result.metadata["gate"]["profile"] == "capable"

    async def test_without_a_plan_the_same_profile_retries(self, temp_dir: Path) -> None:
        """The default is unchanged: retry with feedback, same executor."""
        daemon, cheap, capable = self._pair(temp_dir)

        result = await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"), temp_dir, "", [], "cheap"
        )

        assert result.is_failure()
        assert (cheap.calls, capable.calls) == (2, 0)

    async def test_a_plan_that_succeeds_first_never_reaches_the_rest(self, temp_dir: Path) -> None:
        """Escalation is only paid for when it is needed — that is the point."""
        daemon, cheap, capable = self._pair(temp_dir)
        cheap.succeeds = True

        await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"),
            temp_dir,
            "",
            [],
            "cheap",
            plan=["cheap", "capable"],
        )

        assert (cheap.calls, capable.calls) == (1, 0)

    def test_a_plan_naming_an_unknown_profile_is_refused(self, temp_dir: Path) -> None:
        daemon, _, _ = self._pair(temp_dir)

        assert daemon._valid_plan(["cheap", "ghost"]) is None
        assert daemon._valid_plan("cheap") is None
        assert daemon._valid_plan(["cheap", "capable"]) == ["cheap", "capable"]


class TestAnswerAsDeliverable:
    """A lookup is answered by its answer, not by a commit.

    "Read issue 42 and report its contents back" has nothing to commit, and
    that is most of what one instance asks another for. The deliverable check
    cannot tell a read-only request apart from an executor describing work it
    never did, so it failed both — and a peer that ran the tool and reported
    the contents verbatim was recorded as having failed.
    """

    def test_no_commits_still_fails_when_a_file_was_wanted(self) -> None:
        from lrd.engine.evaluator import Evaluation

        result = ExecutorResult(task_id="t", outcome="failure", summary="described it")
        result.metadata["deliverable"] = "no_commits"
        evaluation = Evaluation(task_id="t", outcome_assessment="...", goal_met=False)

        assert _waived(result, evaluation) is False
        assert result.outcome == "failure"

    def test_an_answered_lookup_is_not_a_failure(self) -> None:
        from lrd.engine.evaluator import Evaluation

        result = ExecutorResult(task_id="t", outcome="failure", summary="here is issue 42 ...")
        result.metadata["deliverable"] = "no_commits"
        evaluation = Evaluation(task_id="t", outcome_assessment="...", goal_met=True)

        assert _waived(result, evaluation) is True

    def test_a_run_that_committed_is_untouched(self) -> None:
        from lrd.engine.evaluator import Evaluation

        result = ExecutorResult(task_id="t", outcome="success", summary="committed")
        evaluation = Evaluation(task_id="t", outcome_assessment="...", goal_met=True)

        assert _waived(result, evaluation) is False


def _waived(result: ExecutorResult, evaluation: Any) -> bool:
    """The daemon's rule, in one place so the test states it exactly."""
    return bool(
        evaluation is not None
        and evaluation.goal_met
        and result.metadata.get("deliverable") == "no_commits"
        and not result.is_success()
    )


class TestGateGradesTheRightTree:
    """A gate that leaves the worktree is recorded even when it passes.

    A failing escaped gate at least gets looked at. A *passing* one certifies
    work it never examined, and nothing downstream can tell the difference —
    so the record has to carry it.
    """

    async def test_a_passing_escaped_gate_is_marked(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, GateFakeExecutor())
        task = _task(verifier="cd /tmp && true")

        result = await daemon._execute_with_gate(task, temp_dir, "", [])

        assert result.metadata["gate"]["passed"] is True
        assert result.metadata["gate"]["escapes_workdir"]

    async def test_an_ordinary_gate_is_not_marked(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, GateFakeExecutor())

        result = await daemon._execute_with_gate(_task(verifier="true"), temp_dir, "", [])

        assert result.metadata["gate"]["escapes_workdir"] == []


class TestGateTimeout:
    """A killed verifier is not a failing assertion, and must not read as one."""

    async def test_the_executor_is_told_it_was_killed_not_failed(self, temp_dir: Path) -> None:
        # "Fix the problem so the verifier passes" about the text "Command
        # timed out after 300s" asks the executor to debug a sentence.
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake, retries=1)
        daemon.config.gate_timeout = 1

        await daemon._execute_with_gate(_task(verifier="sleep 30"), temp_dir, "", [])

        retry = fake.goals[-1]
        assert "did not finish" in retry and "killed, not failed" in retry
        assert "does not terminate" in retry  # names the usual cause

    async def test_an_ordinary_failure_still_gets_the_output(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake, retries=1)

        await daemon._execute_with_gate(_task(verifier="false"), temp_dir, "", [])

        retry = fake.goals[-1]
        assert "failed verification" in retry and "did not finish" not in retry


class TestVerifiedMeansDelivered:
    """A gate passes in the worktree; the branch is what anyone reads.

    Measured on a 20-task run: 15 gates passed, 10 branches carried a commit.
    The verifier runs against the working tree, so five runs scored a
    verified pass for work that exists nowhere a reviewer would look — and
    `verified_rate` is the fitness signal the evolution gate reads.
    """

    def _recorded(self, gate_passed: bool, deliverable: str | None) -> bool | None:
        metadata: dict = {"gate": {"passed": gate_passed}}
        if deliverable:
            metadata["deliverable"] = deliverable
        gate = metadata.get("gate") or {}
        return (
            bool(gate.get("passed")) and metadata.get("deliverable") != "no_commits"
            if gate
            else None
        )

    def test_a_pass_with_no_commit_is_not_verified(self) -> None:
        assert self._recorded(True, "no_commits") is False

    def test_a_pass_with_a_commit_is_verified(self) -> None:
        assert self._recorded(True, None) is True

    def test_a_failing_gate_stays_failed_however_it_committed(self) -> None:
        assert self._recorded(False, None) is False


class TestARetryIsPartOfWhatTheTaskCost:
    """Only the last attempt's transcript reached `_record_step_counts`, so a
    task that failed its gate twice and passed on the third reported the cost
    of one run — and an arm that needs retries looked as cheap as one that
    does not."""

    class Costly(GateFakeExecutor):
        async def execute(self, goal, work_dir, task_id, system_prompt="", **kwargs):
            result = await super().execute(goal, work_dir, task_id, system_prompt, **kwargs)
            result.output = "three calls"
            result.metadata["usage"] = {"input_tokens": 100, "output_tokens": 10}
            return result

        def parse_transcript(self, output: str):
            from lrd.engine.base import TranscriptEvent

            return [TranscriptEvent(kind="tool_call", text="x") for _ in range(3)]

    async def test_every_attempt_is_counted(self, temp_dir: Path) -> None:
        fake = self.Costly(create_file_on_attempt=3)
        daemon = _daemon(temp_dir, fake, retries=2)

        result = await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"), temp_dir, "", []
        )
        daemon._record_step_counts(result, fake.parse_transcript(result.output))

        usage = result.metadata["usage"]
        assert result.metadata["gate"]["attempts"] == 3
        assert usage["tool_calls"] == 9
        assert usage["input_tokens"] == 300 and usage["output_tokens"] == 30

    async def test_counting_twice_does_not_double_it(self, temp_dir: Path) -> None:
        fake = self.Costly(create_file_on_attempt=2)
        daemon = _daemon(temp_dir, fake, retries=2)
        result = await daemon._execute_with_gate(
            _task(verifier="test -f done.txt"), temp_dir, "", []
        )
        steps = fake.parse_transcript(result.output)
        daemon._record_step_counts(result, steps)
        daemon._record_step_counts(result, steps)
        assert result.metadata["usage"]["input_tokens"] == 200

    async def test_one_attempt_is_unchanged(self, temp_dir: Path) -> None:
        fake = self.Costly()
        daemon = _daemon(temp_dir, fake)
        result = await daemon._execute_with_gate(_task(verifier="true"), temp_dir, "", [])
        daemon._record_step_counts(result, fake.parse_transcript(result.output))
        assert result.metadata["usage"]["tool_calls"] == 3
        assert "earlier_attempts" not in result.metadata


class TestTheGateIsConfinedLikeTheRun:
    """Catches: the verifier running unconfined in a tree the task wrote,
    where it executes the task's code (a `conftest.py`, a Makefile)."""

    async def test_the_verifier_runs_inside_the_task_s_wrapper(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = AgentDaemon(
            temp_dir / "data",
            DaemonConfig(max_gate_retries=0, sandbox=["env", "LRD_GATE_CONFINED=1"]),
        )
        daemon._pool.register("fake", fake)
        daemon._pool.default = "fake"

        result = await daemon._execute_with_gate(
            _task(verifier='test "$LRD_GATE_CONFINED" = 1'), temp_dir, "", []
        )

        assert result.metadata["gate"]["passed"] is True

    async def test_an_unconfined_instance_runs_it_as_written(self, temp_dir: Path) -> None:
        fake = GateFakeExecutor()
        daemon = _daemon(temp_dir, fake, retries=0)

        result = await daemon._execute_with_gate(
            _task(verifier='test -z "$LRD_GATE_CONFINED"'), temp_dir, "", []
        )

        assert result.metadata["gate"]["passed"] is True
