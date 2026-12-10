"""Tests for the judge's post-failure reflection (daemon._reflect_on_failure).

This is the step that turns "this run failed" into "somebody else should do
it". It sits in the critical path of every failed task, so the cases that
matter are the ones where it must *not* fire: a passing gate, a peer that
asked us for the work in the first place.
"""

from pathlib import Path
from typing import Any

from lrd.core.result import Result
from lrd.engine.base import ExecutorResult
from lrd.engine.evaluator import Evaluation
from lrd.federation.bbs import Task, TaskState
from lrd.federation.fleet import FleetMessage, Peer
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


class FakeFleet:
    """A fleet with one peer, recording whatever is sent to it."""

    def __init__(self, peers: list[Peer]):
        self._peers = peers
        self.sent: list[FleetMessage] = []
        self._outbox: list[FleetMessage] = []

    def fetch(self) -> Result[list[Peer]]:
        return Result.ok(self._peers)

    def send(
        self, message: FleetMessage, origin_depth: int = 0, taken: Any = ()
    ) -> Result[str]:
        self.sent.append(message)
        self._outbox.append(message)
        return Result.ok(message.task_id)

    def outbox(self) -> list[FleetMessage]:
        return list(self._outbox)


def _peer(agent_id: str = "registry") -> Peer:
    return Peer(
        agent_id=agent_id,
        card={
            "description": "runs the model stack",
            "x-lrd": {"capability_tokens": ["model:registry"]},
        },
        signed=True,
        bound=True,
    )


def _task(verifier: str = "true", **kw: Any) -> Task:
    return Task(
        task_id="t-reflect",
        submitter_id=kw.pop("submitter_id", "human"),
        submitter_fingerprint="SHA256:x",
        goal="write the timeline",
        verifier=verifier,
        **kw,
    )


def _result(passed: bool | None) -> ExecutorResult:
    metadata: dict[str, Any] = {}
    if passed is not None:
        metadata["gate"] = {"passed": passed}
    return ExecutorResult(
        task_id="t-reflect",
        outcome="success",
        summary="I will not do that",
        metadata=metadata,
    )


def _daemon(tmp: Path, peers: list[Peer], verdict: str) -> AgentDaemon:
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    # Without an identity there is nobody to ask on behalf of, and reflection
    # returns before it does anything — which would make every assertion here
    # pass for the wrong reason.
    (data / "agent.md").write_text("---\nname: analyst\n---\nI am the analyst.")
    daemon = AgentDaemon(data, DaemonConfig())
    assert daemon._agent is not None
    daemon._fleet = FakeFleet(peers)  # type: ignore[assignment]
    daemon.judged: list[str] = []  # type: ignore[attr-defined]

    async def judge(prompt: str, name: str) -> str:
        daemon.judged.append(prompt)  # type: ignore[attr-defined]
        return verdict

    daemon._run_judge = judge  # type: ignore[assignment,method-assign]
    return daemon


ESCALATE = '{"cause": "the model refuses", "fixable_here": false, "peer": "registry", "reason": "it has others"}'


class TestReflectOnFailure:
    async def test_asks_a_peer_when_the_gate_failed(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)

        asked = await daemon._reflect_on_failure(_task(), _result(passed=False))

        assert asked is True
        sent = daemon._fleet.sent  # type: ignore[attr-defined]
        assert len(sent) == 1
        assert sent[0].to == "registry"
        # The local task's own id, so the answer can close the task that
        # prompted it. Anything else and the round trip never completes.
        assert sent[0].task_id == "t-reflect"
        assert sent[0].verifier == "true"
        assert "could not: the model refuses" in sent[0].context

    async def test_a_quoted_false_is_recorded_as_it_is_acted_on(self, temp_dir: Path) -> None:
        """The decision read `fixable_here` through `_as_bool`; the record used
        `bool()`, under which the string "false" is true — so a hand-over was
        logged as "fixable here"."""
        from lrd.runtime.audit import read_events

        quoted = '{"cause": "no route", "fixable_here": "false", "peer": "registry"}'
        daemon = _daemon(temp_dir, [_peer()], quoted)

        assert await daemon._reflect_on_failure(_task(), _result(passed=False)) is True
        [record] = list(read_events(daemon.data_path, "failure_reflection"))
        assert record["fixable_here"] is False

    async def test_a_passing_gate_is_not_a_failure(self, temp_dir: Path) -> None:
        """A refusal can be a *successful run*. The gate is what decides."""
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)

        asked = await daemon._reflect_on_failure(_task(), _result(passed=True))

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]

    async def test_fixable_here_stays_here(self, temp_dir: Path) -> None:
        verdict = '{"cause": "flaky", "fixable_here": true, "peer": "registry", "reason": "retry"}'
        daemon = _daemon(temp_dir, [_peer()], verdict)

        asked = await daemon._reflect_on_failure(_task(), _result(passed=False))

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]

    async def test_work_is_never_handed_back_to_whoever_asked(self, temp_dir: Path) -> None:
        """Both sides reflect, so without this the goal bounces for ever."""
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        task = _task(submitter_id="registry", source="fleet")

        asked = await daemon._reflect_on_failure(task, _result(passed=False))

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]

    async def test_no_peers_means_nothing_to_ask(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [], ESCALATE)

        assert await daemon._reflect_on_failure(_task(), _result(passed=False)) is False

    async def test_the_judge_is_told_what_the_gate_was(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)

        await daemon._reflect_on_failure(
            _task(verifier="grep -c name answer.md"), _result(passed=False)
        )

        prompt = daemon.judged[0]  # type: ignore[attr-defined]
        assert "grep -c name answer.md" in prompt
        assert "registry" in prompt


class TestJudgeSilence:
    """A judge that did not answer is an outage, not a decision.

    Both arrive as an empty verdict, and the defaults (`fixable_here` True,
    no peer) then read the silence as "keep it here". One run was misread
    this way: the judge had died at startup, and the log showed a reflection
    that considered escalating and declined.
    """

    async def test_no_verdict_is_recorded_as_no_verdict(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], "the model was unavailable")
        logged: list[dict[str, Any]] = []
        daemon._audit.log = lambda event, task_id="", **f: logged.append({"event": event, **f})  # type: ignore[method-assign]

        asked = await daemon._reflect_on_failure(_task(), _result(passed=False))

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]
        record = next(r for r in logged if r["event"] == "failure_reflection")
        assert "no verdict" in record["reason"]

    async def test_a_real_verdict_is_not_mistaken_for_silence(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        logged: list[dict[str, Any]] = []
        daemon._audit.log = lambda event, task_id="", **f: logged.append({"event": event, **f})  # type: ignore[method-assign]

        assert await daemon._reflect_on_failure(_task(), _result(passed=False)) is True
        record = next(r for r in logged if r["event"] == "failure_reflection")
        assert "no verdict" not in record["reason"]
        assert record["cause"] == "the model refuses"


def _evaluation(goal_met: bool | None) -> Evaluation:
    return Evaluation(task_id="t-reflect", outcome_assessment="...", goal_met=goal_met)


class TestGoalMetDecidesWithoutAGate:
    """Without a verifier, "was the job done" is the evaluator's to answer.

    It is asked on every run and the answer used to be recorded and dropped,
    leaving "the executor committed something and reported success" as the
    only test. An instance that cannot do the work commits a clear account of
    why it could not, reports success, and passes that test.
    """

    async def test_goal_not_met_escalates_without_a_verifier(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        result = _result(passed=None)  # no gate ran
        result.metadata["deliverable"] = "committed"

        asked = await daemon._reflect_on_failure(
            _task(verifier=""), result, _evaluation(goal_met=False)
        )

        assert asked is True
        assert daemon._fleet.sent[0].to == "registry"  # type: ignore[attr-defined]

    async def test_goal_met_does_not_escalate(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)

        asked = await daemon._reflect_on_failure(
            _task(verifier=""), _result(passed=None), _evaluation(goal_met=True)
        )

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]

    async def test_a_verifier_still_outranks_the_evaluator(self, temp_dir: Path) -> None:
        """A gate command is evidence; an evaluator's opinion is an opinion."""
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)

        asked = await daemon._reflect_on_failure(
            _task(verifier="true"), _result(passed=True), _evaluation(goal_met=False)
        )

        assert asked is False

    async def test_silence_from_the_evaluator_falls_back(self, temp_dir: Path) -> None:
        """`goal_met` absent is an unanswered question, not a "yes"."""
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        result = _result(passed=None)
        result.outcome = "failure"

        asked = await daemon._reflect_on_failure(
            _task(verifier=""), result, _evaluation(goal_met=None)
        )

        assert asked is True


class TestTheAgentAsksFirst:
    """The judge is the fallback, not the route.

    An agent that knows it lacks something asks the peer that has it — no
    judge involved. Reflection exists for the failures where nobody asked:
    a model that declined rather than reporting a gap, a run that timed out.
    When the agent did ask, asking again puts a second copy of the same
    question on the peer's queue, and the peer answers both.
    """

    async def test_no_second_ask_when_the_agent_already_addressed_it(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        task = _task()
        # The executor addressed this itself, under its own message id.
        daemon._fleet.send(  # type: ignore[attr-defined]
            FleetMessage(task_id="analyst-20260921", to="registry", goal=task.goal)
        )
        daemon._fleet.sent.clear()  # type: ignore[attr-defined]

        asked = await daemon._reflect_on_failure(task, _result(passed=False))

        assert asked is False
        assert daemon._fleet.sent == []  # type: ignore[attr-defined]

    async def test_a_different_goal_outstanding_does_not_block_it(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        daemon._fleet.send(  # type: ignore[attr-defined]
            FleetMessage(task_id="analyst-1", to="registry", goal="something else")
        )
        daemon._fleet.sent.clear()  # type: ignore[attr-defined]

        assert await daemon._reflect_on_failure(_task(), _result(passed=False)) is True


class TestTheHandOffParks:
    def _on_board(self, daemon: AgentDaemon) -> Task:
        bbs = daemon._bbs
        task = bbs.publish_task(
            goal="write the timeline",
            submitter_id="human",
            submitter_fingerprint="SHA256:x",
            verifier="true",
        ).value
        bbs.approve_task(task.task_id, approved_by="human")
        return bbs.claim_task(task.task_id).value

    async def test_it_parks_and_notes_what_it_sent(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        task = self._on_board(daemon)

        assert await daemon._reflect_on_failure(task, _result(passed=False)) is True

        board = daemon._bbs.get_task(task.task_id).value
        assert board.state is TaskState.AWAITING_PEER  # holds no slot, like any hand-off
        assert board.fleet_sent == {task.task_id: "delegate"}

    async def test_work_handed_over_once_is_not_handed_over_again(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, [_peer()], ESCALATE)
        task = self._on_board(daemon)
        await daemon._reflect_on_failure(task, _result(passed=False))
        bbs = daemon._bbs
        bbs.record_peer_answer(task.task_id, task.task_id, "registry", "answered", "half of it")
        assert bbs.settle(task.task_id).success  # gated: resumes here
        daemon._fleet._outbox.clear()  # type: ignore[attr-defined]  # the sync drops what settled
        again = bbs.claim_task(task.task_id).value

        assert await daemon._reflect_on_failure(again, _result(passed=False)) is False
        assert len(daemon._fleet.sent) == 1  # type: ignore[attr-defined]
