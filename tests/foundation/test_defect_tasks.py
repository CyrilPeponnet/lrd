"""A repair must carry its own proof, and that proof is checked when it is filed.

Defect work is gated differently from harness evolution, on purpose. The
evolution canary answers *"is this harness better on average"* — a question
needing samples, matched arms and a noise floor, and one that produced four
contaminated measurements in a single day here. A repair answers *"is this
specific failure gone"*, and one command settles it.

The whole mechanism is that the gate must **fail at filing time**. A repair
task whose verifier already passes is not a repair; it is a description of
something that is not happening, and after the fact nothing can tell the two
apart.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from lrd.runtime.verifier import reproduces


class TestReproduces:
    def test_a_failing_command_reproduces(self, temp_dir: Path) -> None:
        shown, _ = reproduces("false", temp_dir)
        assert shown is True

    def test_a_passing_command_does_not(self, temp_dir: Path) -> None:
        shown, _ = reproduces("true", temp_dir)
        assert shown is False

    def test_the_output_comes_back_for_the_filer_to_read(self, temp_dir: Path) -> None:
        shown, output = reproduces("echo 'boom: index out of range' && false", temp_dir)
        assert shown and "index out of range" in output

    def test_an_empty_verifier_proves_nothing(self, temp_dir: Path) -> None:
        shown, why = reproduces("", temp_dir)
        assert shown is False and "no verifier" in why

    def test_a_reproduction_that_times_out_proves_nothing(self, temp_dir: Path) -> None:
        # An error is not evidence of the defect it was meant to demonstrate.
        shown, why = reproduces("sleep 5", temp_dir, timeout=1)
        assert shown is False and "timed out" in why

    def test_it_runs_where_it_is_told(self, temp_dir: Path) -> None:
        (temp_dir / "present.txt").write_text("here")
        assert reproduces("test -f present.txt", temp_dir)[0] is False
        assert reproduces("test -f absent.txt", temp_dir)[0] is True


class TestTheRepairLoopIsSelfGating:
    """A real repair turns its own gate from failing to passing."""

    def test_the_gate_flips_when_the_defect_is_fixed(self, temp_dir: Path) -> None:
        repo = temp_dir / "repo"
        (repo / "pkg").mkdir(parents=True)
        (repo / "pkg" / "mod.py").write_text("def widen(n):\n    return n\n")
        test = repo / "test_mod.py"
        test.write_text(
            "from pkg.mod import widen\n\ndef test_widen():\n    assert widen(2) == 4\n"
        )
        gate = f"{subprocess.sys.executable} -m pytest test_mod.py -q --no-cov -p no:cacheprovider"

        # Filed: the defect is real, so the gate fails.
        assert reproduces(gate, repo)[0] is True

        # Repaired.
        (repo / "pkg" / "mod.py").write_text("def widen(n):\n    return n * 2\n")

        # The same command now passes — which is the entire merge criterion.
        assert reproduces(gate, repo)[0] is False


class TestTheInstanceFilesItsOwnRepairs:
    """The judge proposes; the reproduction disposes.

    This is the half of self-improvement that needs no canary. The judge is
    asked whether the harness caused a failure, but it cannot file on its own
    say-so: the command it writes has to fail when run. A judge that is
    confident and wrong writes one that passes, and the report is dropped —
    which costs one command and closes the failure mode that produced four
    bad measurements in a day.
    """

    def _daemon(self, tmp_path: Path, answer: str):
        from unittest.mock import AsyncMock, patch

        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "inst"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)  # the framework subtree
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")

        daemon = AgentDaemon(data, DaemonConfig())
        patcher = patch.object(daemon, "_run_judge", AsyncMock(return_value=answer))
        patcher.start()
        return daemon, instance

    def _failure(self, verifier: str = "false"):
        from lrd.engine.base import ExecutorResult
        from lrd.federation.queue import Task

        task = Task(
            task_id="t-1",
            submitter_id="a-01",
            submitter_fingerprint="SHA256:x",
            goal="do the thing",
            verifier=verifier,
        )
        result = ExecutorResult(
            task_id="t-1",
            outcome="failure",
            summary="it broke",
            metadata={"gate": {"passed": False, "output": "boom"}},
        )
        return task, result

    async def test_a_reproduced_defect_is_filed(self, tmp_path: Path) -> None:
        daemon, _ = self._daemon(
            tmp_path,
            json.dumps(
                {
                    "reasoning": "the instruction contradicts itself",
                    "kind": "defect",
                    "summary": "contradictory instruction",
                    "reproduction": "false",  # fails, so it reproduces
                }
            ),
        )
        assert await daemon._maybe_file_repair(*self._failure()) is True

        filed = [t for t in daemon._bbs.get_all_tasks() if t.kind == "defect"]
        assert len(filed) == 1
        assert filed[0].verifier == "false"
        assert "contradictory instruction" in filed[0].goal
        assert filed[0].source == "repair:self"

    async def test_a_defect_that_does_not_reproduce_is_refused(self, tmp_path: Path) -> None:
        # The judge is sure. The command passes. Nothing is filed.
        daemon, _ = self._daemon(
            tmp_path,
            json.dumps(
                {
                    "reasoning": "definitely the harness",
                    "kind": "defect",
                    "summary": "a confident guess",
                    "reproduction": "true",
                }
            ),
        )
        assert await daemon._maybe_file_repair(*self._failure()) is False
        assert not [t for t in daemon._bbs.get_all_tasks() if t.kind == "defect"]

    async def test_ordinary_work_failures_file_nothing(self, tmp_path: Path) -> None:
        daemon, _ = self._daemon(
            tmp_path,
            json.dumps(
                {
                    "reasoning": "the approach was wrong, the harness is fine",
                    "kind": "none",
                    "summary": "",
                    "reproduction": "",
                }
            ),
        )
        assert await daemon._maybe_file_repair(*self._failure()) is False

    async def test_a_judge_that_returns_prose_files_nothing(self, tmp_path: Path) -> None:
        daemon, _ = self._daemon(tmp_path, "I think the harness might be at fault here.")
        assert await daemon._maybe_file_repair(*self._failure()) is False

    async def test_an_instance_with_no_framework_checkout_reports_nothing(
        self, tmp_path: Path
    ) -> None:
        # Honest state for an instance with nowhere to do the repair.
        daemon, instance = self._daemon(
            tmp_path,
            json.dumps(
                {
                    "reasoning": "x",
                    "kind": "defect",
                    "summary": "y",
                    "reproduction": "false",
                }
            ),
        )
        (instance / "lrd").rmdir()
        assert await daemon._maybe_file_repair(*self._failure()) is False


class TestAGateThatTestsNothingIsNotAReproduction:
    """`reproduces()` cannot tell red-for-the-right-reason from red-because-
    the-command-is-broken, and that is undecidable without the fix in hand.
    Two cases are decidable, and both were measured on live runs here.
    """

    def test_a_command_the_shell_cannot_find_proves_nothing(self, tmp_path: Path) -> None:
        # A judge wrote a reproduction invoking `python`, which is not on PATH
        # on this machine. It went red as convincingly as a real one.
        shown, output = reproduces("definitely-not-a-real-command --check", tmp_path)
        assert shown is False
        assert "could not find the command" in output

    def test_claiming_a_thing_is_missing_still_works(self, tmp_path: Path) -> None:
        # The rule must not block an honest gap. Something ran and reported
        # the absence, so the status is 1, not 127.
        shown, _ = reproduces("command -v definitely-not-a-real-command", tmp_path)
        assert shown is True

    def test_a_semicolon_gate_grades_only_its_last_command(self) -> None:
        from lrd.runtime.verifier import critique

        # Verbatim shape of one a judge wrote: the interesting command is in
        # the middle and its status reaches nothing.
        faults = critique(
            "grep -q x SKILL.md; lrd memory create --body b 2>&1 | grep -q 'unrecognized'"
        )
        assert any("only the last command" in f for f in faults)

    def test_and_and_or_are_left_alone(self) -> None:
        from lrd.runtime.verifier import critique

        assert critique("make lint && make test") == []
        assert critique("pytest -q tests/test_x.py") == []

    def test_a_semicolon_inside_a_string_is_not_a_chain(self) -> None:
        from lrd.runtime.verifier import critique

        assert critique("""grep -q "a; b" notes.md""") == []

    async def test_an_unsound_gate_is_refused_before_it_is_run(self, tmp_path: Path) -> None:
        from unittest.mock import AsyncMock, patch

        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.federation.queue import Task
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "i" / "data"
        (tmp_path / "i" / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())
        patch.object(
            daemon,
            "_run_judge",
            AsyncMock(
                return_value=json.dumps(
                    {
                        "reasoning": "documented wrong",
                        "kind": "defect",
                        "summary": "the skill documents a flag that does not exist",
                        # `false` on its own would reproduce; behind a `;` it decides nothing.
                        "reproduction": "grep -q nothing-here SKILL.md; false",
                    }
                )
            ),
        ).start()

        task = Task(
            task_id="t-1",
            submitter_id="a-01",
            submitter_fingerprint="SHA256:x",
            goal="record a memory",
            verifier="true",
        )
        result = ExecutorResult(task_id="t-1", outcome="failure", summary="broke")
        assert await daemon._maybe_file_repair(task, result) is False
        assert not [t for t in daemon._bbs.get_all_tasks() if t.kind == "defect"]


class TestGapsSurfaceOnSuccesses:
    """A missing capability does not announce itself by failing.

    It announces itself by the work being done the long way round — twenty
    tool calls at a time, on every task of the same shape. Triaging only
    failures can therefore never find one, which is the hole this closes:
    evolution is not only about what broke, it is also about what was never
    there.
    """

    def _daemon(self, tmp_path: Path, history: list[int]):
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        from lrd.core import runlog

        log = runlog.path(data)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "".join(
                json.dumps({"event": "outcome", "task_id": f"t{i}", "usage": {"tool_calls": c}})
                + "\n"
                for i, c in enumerate(history)
            )
        )
        return AgentDaemon(data, DaemonConfig())

    def _result(self, calls: int, ok: bool = True):
        from lrd.engine.base import ExecutorResult

        return ExecutorResult(
            task_id="t",
            outcome="success" if ok else "failure",
            summary="s",
            metadata={"usage": {"tool_calls": calls}},
        )

    def test_an_ordinary_success_is_not_triaged(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, [10, 11, 12, 10, 11, 12])
        assert daemon._worth_triaging(self._result(11)) is False

    def test_a_success_that_cost_far_more_than_usual_is(self, tmp_path: Path) -> None:
        # Done the long way round: the shape of a missing capability.
        daemon = self._daemon(tmp_path, [10, 11, 12, 10, 11, 12])
        assert daemon._worth_triaging(self._result(40)) is True

    def test_every_failure_is_triaged_however_cheap(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, [10, 11, 12, 10, 11, 12])
        assert daemon._worth_triaging(self._result(1, ok=False)) is True

    def test_a_short_run_is_never_laborious(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, [1, 1, 1, 1, 1, 1])
        assert daemon._worth_triaging(self._result(4)) is False

    def test_a_recovered_error_is_triaged_however_cheap(self, tmp_path: Path) -> None:
        """The other signal, and the one that does not depend on cost.

        "The documented command was rejected and I found the real one" is a
        five-call run and a harness defect. Measured: an instance whose memory
        skill documented flags argparse rejects hit the error, recovered, and
        finished in five real calls — under every threshold the count has.
        """
        from lrd.engine.base import ExecutorResult

        daemon = self._daemon(tmp_path, [10, 11, 12, 10, 11, 12])
        ok_but_recovered = ExecutorResult(
            task_id="t",
            outcome="success",
            summary="done",
            metadata={"usage": {"tool_calls": 5, "tool_errors": 1}},
        )
        assert daemon._worth_triaging(ok_but_recovered) is True

    def test_a_clean_cheap_success_is_still_left_alone(self, tmp_path: Path) -> None:
        from lrd.engine.base import ExecutorResult

        daemon = self._daemon(tmp_path, [10, 11, 12, 10, 11, 12])
        clean = ExecutorResult(
            task_id="t",
            outcome="success",
            summary="done",
            metadata={"usage": {"tool_calls": 5, "tool_errors": 0}},
        )
        assert daemon._worth_triaging(clean) is False

    def test_with_no_history_the_floor_decides(self, tmp_path: Path) -> None:
        """A fresh instance used to be unable to triage a success at all.

        Requiring a median meant the first five runs were guaranteed silent,
        and those are exactly the runs where the harness is least adapted to
        the work. Measured: an instance whose memory skill documented a flag
        argparse rejects hit the error, read the usage, recovered, and
        succeeded in eleven calls — the clearest case there is, in the window
        where the rule promised to ignore it.
        """
        daemon = self._daemon(tmp_path, [])
        assert daemon._worth_triaging(self._result(40)) is True
        assert daemon._worth_triaging(self._result(11)) is True
        # The floor still holds: with no baseline, "laborious" is all there is.
        assert daemon._worth_triaging(self._result(4)) is False

    async def test_a_gap_is_filed_as_a_gap(self, tmp_path: Path) -> None:
        from unittest.mock import AsyncMock, patch

        from lrd.federation.bbs import BBS
        from lrd.federation.queue import Task
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "i"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())
        patch.object(
            daemon,
            "_run_judge",
            AsyncMock(
                return_value=json.dumps(
                    {
                        "reasoning": "twenty calls every time because no command does it",
                        "kind": "gap",
                        "summary": "no prune command",
                        "reproduction": "false",
                    }
                )
            ),
        ).start()

        task = Task(task_id="t", submitter_id="a-01", submitter_fingerprint="f", goal="g")
        assert await daemon._maybe_file_repair(task, self._result(40)) is True

        filed = [t for t in daemon._bbs.get_all_tasks() if t.kind == "gap"]
        assert len(filed) == 1 and "Add what is missing" in filed[0].goal


class TestAQuestionIsAValidVerdict:
    """The common case is seeing the problem and not the fix.

    "That took thirty tool calls" is a fact; "a different executor would take
    ten" is a guess, and a guess dressed as a gap is precisely what the
    reproduction gate exists to refuse. Refusing it is only half an answer,
    though — the instance still noticed something real, and with nowhere to
    put it the observation is thrown away.

    So `investigate` is the third verdict. It produces a finding rather than
    a change, which is why it needs no reproduction and why it cannot merge
    anything. What bounds it is a budget, because a verdict that costs
    nothing to file is the one a judge reaches for every time.
    """

    def _daemon(self, tmp_path: Path, answer: str, **cfg):
        from unittest.mock import AsyncMock, patch

        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "inst" / "data"
        (tmp_path / "inst" / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")

        daemon = AgentDaemon(data, DaemonConfig(**cfg))
        patch.object(daemon, "_run_judge", AsyncMock(return_value=answer)).start()
        return daemon

    def _verdict(self, **over) -> str:
        base = {
            "reasoning": "thirty tool calls for one edit, every time",
            "kind": "investigate",
            "summary": "the executor may be the wrong shape for this work",
            "reproduction": "",
            "question": "Do tasks of this shape take fewer tool calls under pi?",
            "decides": "whether to switch the default executor profile",
        }
        return json.dumps({**base, **over})

    def _run(self, verifier: str = "false"):
        from lrd.engine.base import ExecutorResult
        from lrd.federation.queue import Task

        task = Task(
            task_id="t-1",
            submitter_id="a-01",
            submitter_fingerprint="SHA256:x",
            goal="edit the config",
            verifier=verifier,
        )
        result = ExecutorResult(
            task_id="t-1",
            outcome="failure",
            summary="took forever",
            metadata={"gate": {"passed": False, "output": "boom"}},
        )
        return task, result

    async def test_a_question_is_filed_without_a_reproduction(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, self._verdict())
        assert await daemon._maybe_file_repair(*self._run()) is True

        filed = [t for t in daemon._bbs.get_all_tasks() if t.kind == "investigate"]
        assert len(filed) == 1
        assert filed[0].source == "investigate:self"
        assert filed[0].priority == "low"
        assert "fewer tool calls under pi" in filed[0].goal
        assert "whether to switch the default executor profile" in filed[0].goal

    async def test_the_finding_is_the_deliverable(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, self._verdict())
        await daemon._maybe_file_repair(*self._run())
        [filed] = [t for t in daemon._bbs.get_all_tasks() if t.kind == "investigate"]

        # The gate says the finding exists. It deliberately does not say what
        # the finding contains: a gate that knew the answer would mean the
        # question was already settled.
        assert filed.verifier.startswith("test -s ")
        assert "findings/" in filed.verifier
        assert not Path(filed.verifier.split(None, 2)[2]).exists()

    async def test_a_question_that_decides_nothing_is_refused(self, tmp_path: Path) -> None:
        # Curiosity. The prompt says so, and the code says so too, because a
        # model that omits the field must not spend the budget by omission.
        daemon = self._daemon(tmp_path, self._verdict(decides=""))
        assert await daemon._maybe_file_repair(*self._run()) is False
        assert not [t for t in daemon._bbs.get_all_tasks() if t.kind == "investigate"]

    async def test_a_verdict_with_no_question_is_refused(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, self._verdict(question="   "))
        assert await daemon._maybe_file_repair(*self._run()) is False

    async def test_only_so_many_may_be_open_at_once(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, self._verdict())
        assert await daemon._maybe_file_repair(*self._run()) is True
        # The second one is a different question and still refused: the cap is
        # on attention, not on duplicates.
        daemon2_answer = self._verdict(question="Is the memory map too large?")
        from unittest.mock import AsyncMock, patch

        patch.object(daemon, "_run_judge", AsyncMock(return_value=daemon2_answer)).start()
        assert await daemon._maybe_file_repair(*self._run()) is False
        assert len([t for t in daemon._bbs.get_all_tasks() if t.kind == "investigate"]) == 1

    async def test_the_budget_is_configurable(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, self._verdict(), max_open_investigations=2)
        assert await daemon._maybe_file_repair(*self._run()) is True
        assert await daemon._maybe_file_repair(*self._run()) is True
        assert await daemon._maybe_file_repair(*self._run()) is False

    async def test_a_finished_investigation_frees_the_budget(self, tmp_path: Path) -> None:
        # The cap counts what is *outstanding*. An instance that asked one
        # question a year ago is not thereby barred from asking another.
        daemon = self._daemon(tmp_path, self._verdict())
        await daemon._maybe_file_repair(*self._run())
        [filed] = [t for t in daemon._bbs.get_all_tasks() if t.kind == "investigate"]
        daemon._bbs.approve_task(filed.task_id)
        daemon._bbs.claim_task(filed.task_id)
        daemon._bbs.complete_task(filed.task_id, outcome="success", summary="found it")

        assert await daemon._maybe_file_repair(*self._run()) is True

    async def test_an_investigation_runs_itself(self, tmp_path: Path) -> None:
        """A cadence that needs a human is not a cadence — and neither is a
        loop. `repair:` and `investigate:` are self-sourced work signed by
        this instance's own key, so they approve like maintenance does."""
        daemon = self._daemon(tmp_path, self._verdict())
        await daemon._maybe_file_repair(*self._run())
        assert [t.task_id for t in daemon._bbs.auto_approve_tasks()]

    async def test_a_repair_runs_itself_too(self, tmp_path: Path) -> None:
        daemon = self._daemon(
            tmp_path,
            json.dumps(
                {
                    "reasoning": "contradiction",
                    "kind": "defect",
                    "summary": "contradictory instruction",
                    "reproduction": "false",
                }
            ),
        )
        assert await daemon._maybe_file_repair(*self._run()) is True
        approved = daemon._bbs.auto_approve_tasks()
        assert [t.kind for t in approved] == ["defect"]


class TestTheJudgeSeesTheLongWayRound:
    """Triage on a success was shown nothing that could make it one.

    It got the goal, the outcome and the final message — and the final
    message is the model's own account of its work. A run that hit a
    documented command, read the usage error, guessed the real flags and
    recovered writes "successfully recorded the entity" and means it.

    Measured: an instance whose memory skill documented flags argparse
    rejects was triaged, and the judge returned `none`. It was right to, on
    its evidence. The evidence was the defect.
    """

    def _events(self):
        from lrd.engine.base import TranscriptEvent

        return [
            TranscriptEvent(kind="message", text="I will follow the skill."),
            TranscriptEvent(
                kind="tool_call",
                tool="bash",
                text='{"command": "lrd memory create entity x --summary a --body b"}',
            ),
            TranscriptEvent(
                kind="tool_result", text="error: unrecognized arguments: --summary --body"
            ),
            TranscriptEvent(
                kind="tool_call",
                tool="bash",
                text='{"command": "lrd memory create entity x --description a"}',
            ),
            TranscriptEvent(kind="tool_result", text=""),
        ]

    def test_the_rejected_command_and_the_recovery_both_survive(self) -> None:
        from lrd.runtime.audit import trace_for_triage

        trace = trace_for_triage(self._events())
        assert "--summary a --body b" in trace
        assert "unrecognized arguments" in trace
        assert "--description a" in trace

    def test_prose_is_left_out(self) -> None:
        # The judge already has the last of the model's account, and it is the
        # least reliable thing in the transcript.
        from lrd.runtime.audit import trace_for_triage

        assert "I will follow the skill" not in trace_for_triage(self._events())

    def test_the_end_is_what_survives_a_squeeze(self) -> None:
        """The recovery is the tell, and it is at the end."""
        from lrd.engine.base import TranscriptEvent
        from lrd.runtime.audit import trace_for_triage

        events = [
            TranscriptEvent(kind="tool_call", tool="bash", text=f"step {i} " + "x" * 150)
            for i in range(40)
        ]
        trace = trace_for_triage(events, budget=600)
        assert "step 39" in trace
        assert "step 0 " not in trace
        assert "earlier step(s) omitted" in trace
        assert len(trace) < 1200

    def test_an_empty_transcript_is_an_empty_trace(self) -> None:
        from lrd.runtime.audit import trace_for_triage

        assert trace_for_triage([]) == ""

    async def test_the_trace_reaches_the_judge(self, tmp_path: Path) -> None:
        from unittest.mock import AsyncMock, patch

        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.federation.queue import Task
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.audit import write_transcript_events
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "i" / "data"
        (tmp_path / "i" / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())
        write_transcript_events(data, "t-1", self._events())

        judge = AsyncMock(return_value=json.dumps({"kind": "none", "reasoning": "", "summary": ""}))
        patch.object(daemon, "_run_judge", judge).start()

        task = Task(
            task_id="t-1",
            submitter_id="a-01",
            submitter_fingerprint="SHA256:x",
            goal="record a memory",
            verifier="true",
        )
        result = ExecutorResult(task_id="t-1", outcome="success", summary="done!")
        await daemon._maybe_file_repair(task, result)

        prompt = judge.call_args[0][0]
        assert "unrecognized arguments" in prompt
        assert "--summary a --body b" in prompt


class TestAResultBelongsToTheCallThatAskedForIt:
    """An executor issuing several calls in one turn gets their results back
    interleaved. Placing each result under "the previous call" was wrong for
    14% of results on a real instance, and a reader shown `ls tests` failing
    under `lrd memory search` concluded the harness's own CLI was the largest
    source of errors. It had two."""

    def test_interleaved_results_land_under_their_own_calls(self) -> None:
        from lrd.engine.base import TranscriptEvent as T
        from lrd.runtime.audit import trace_for_triage

        trace = trace_for_triage(
            [
                T(kind="tool_call", tool="bash", text="lrd memory search x", meta={"id": "a"}),
                T(kind="tool_call", tool="bash", text="ls tests", meta={"id": "b"}),
                T(kind="tool_result", text="No such directory", meta={"id": "b", "is_error": True}),
                T(kind="tool_result", text="3 results", meta={"id": "a"}),
            ]
        )
        lines = trace.splitlines()
        assert "memory search" in lines[0] and "3 results" in lines[1]
        assert "ls tests" in lines[2] and "No such directory" in lines[3]

    def test_a_failed_result_is_marked(self) -> None:
        from lrd.engine.base import TranscriptEvent as T
        from lrd.runtime.audit import trace_for_triage

        trace = trace_for_triage(
            [
                T(kind="tool_call", tool="bash", text="ls tests", meta={"id": "b"}),
                T(kind="tool_result", text="nope", meta={"id": "b", "is_error": True}),
            ]
        )
        assert "✗ nope" in trace

    def test_results_without_ids_still_appear(self) -> None:
        """Older adapters carry no ids; position is the best they can say."""
        from lrd.engine.base import TranscriptEvent as T
        from lrd.runtime.audit import trace_for_triage

        trace = trace_for_triage(
            [
                T(kind="tool_call", tool="bash", text="pytest"),
                T(kind="tool_result", text="1 passed"),
            ]
        )
        assert "1 passed" in trace
