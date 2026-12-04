"""Evaluator tests: parsing and the evaluate-via-executor flow."""

import json

from lrd.engine.base import ExecutorResult
from lrd.engine.evaluator import Evaluation, ExecutorEvaluator, _answered
from tests.engine.test_contract import FakeExecutor

EVAL_JSON = {
    "outcome_assessment": "Goal achieved",
    "follow_up_goals": ["clean up"],
    "confidence": 0.9,
}


def _exec_result(output: str) -> ExecutorResult:
    return ExecutorResult(task_id="t1", outcome="success", summary="ok", output=output)


def _parse(payload: dict) -> Evaluation:
    """What the evaluator makes of one JSON answer."""
    return ExecutorEvaluator()._parse_evaluation("t1", _exec_result(json.dumps(payload)))


class TestParseEvaluation:
    """_parse_evaluation handles clean, fenced, and broken output."""

    def test_clean_json(self) -> None:
        evaluation = ExecutorEvaluator()._parse_evaluation(
            "t1", _exec_result(json.dumps(EVAL_JSON))
        )
        assert evaluation.outcome_assessment == "Goal achieved"
        assert evaluation.quality == 0.9
        assert evaluation.follow_up_goals == ["clean up"]

    def test_fenced_json(self) -> None:
        output = f"Here you go:\n```json\n{json.dumps(EVAL_JSON)}\n```\n"
        evaluation = ExecutorEvaluator()._parse_evaluation("t1", _exec_result(output))
        assert evaluation.outcome_assessment == "Goal achieved"

    def test_garbage_falls_back_to_summary(self) -> None:
        evaluation = ExecutorEvaluator()._parse_evaluation("t1", _exec_result("not json at all"))
        assert evaluation.task_id == "t1"
        assert evaluation.quality == 0.5


class TestEvaluateFlow:
    """evaluate() drives an executor and parses its response."""

    async def test_evaluate_via_injected_executor(self) -> None:
        fake = FakeExecutor(output=json.dumps(EVAL_JSON))
        evaluator = ExecutorEvaluator(executor=fake)

        evaluation = await evaluator.evaluate(
            goal="do the thing",
            result=_exec_result("raw run output"),
            context={},
        )

        assert isinstance(evaluation, Evaluation)
        assert evaluation.quality == 0.9
        # The evaluation ran as a single-turn executor call
        assert fake.calls and fake.calls[0]["kwargs"].get("max_turns") == 1
        assert fake.calls[0]["task_id"] == "eval-t1"

    async def test_executor_error_yields_low_confidence_evaluation(self) -> None:
        class BrokenExecutor(FakeExecutor):
            async def execute(self, *args: object, **kwargs: object) -> ExecutorResult:
                raise RuntimeError("executor down")

        evaluator = ExecutorEvaluator(executor=BrokenExecutor())
        evaluation = await evaluator.evaluate("goal", _exec_result("x"), {})
        assert evaluation.quality == 0.3
        assert "Evaluation failed" in evaluation.outcome_assessment


class TestEvaluatorExecutorConfig:
    """The evaluator's executor must inherit the daemon's adapter config."""

    def test_executor_config_carries_over(self) -> None:
        from lrd.engine.executors.pi import PiExecutor

        evaluator = ExecutorEvaluator(
            executor_name="pi",
            executor_config={"pi_path": "/opt/pi", "provider": "anthropic"},
        )
        executor = evaluator._get_executor()
        assert isinstance(executor, PiExecutor)
        assert executor.pi_path == "/opt/pi"
        assert executor.provider == "anthropic"
        assert executor.model == "haiku"  # evaluator default when config has none

    def test_config_model_wins_over_default(self) -> None:
        evaluator = ExecutorEvaluator(
            executor_name="claude_code",
            executor_config={"model": "sonnet"},
        )
        assert evaluator._get_executor().model == "sonnet"


class TestGoalMetIsTriState:
    """Yes, no and silence are three answers, and only two of them decide."""

    def test_a_string_is_read_rather_than_discarded(self) -> None:
        # The old check was `isinstance(value, bool)`, and the old prompt said
        # `"goal_met": true or false` — so a model answering `"true"` was
        # recorded as "not answered" and the run fell back to a weaker test.
        assert _answered("true") is True
        assert _answered("false") is False
        assert _answered("YES") is True

    def test_a_real_boolean_still_works(self) -> None:
        assert _answered(True) is True
        assert _answered(False) is False

    def test_anything_unrecognised_is_still_silence(self) -> None:
        for value in (None, "", "unsure", 1, [], {"x": 1}):
            assert _answered(value) is None, value


class TestQualityIsNotConfidence:
    """The score the merge gate reads must come from the rubric."""

    def test_quality_wins_over_a_pre_rubric_confidence(self) -> None:
        evaluation = _parse({"outcome_assessment": "x", "quality": 0.25, "confidence": 0.95})
        assert evaluation.quality == 0.25

    def test_an_old_evaluator_output_still_loads(self) -> None:
        assert _parse({"outcome_assessment": "x", "confidence": 0.9}).quality == 0.9

    def test_a_missing_score_does_not_crash(self) -> None:
        assert _parse({"outcome_assessment": "x"}).quality == 0.8
