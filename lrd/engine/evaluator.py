"""Evaluator interface and implementation.

The evaluator is the "critic" of the three-actor architecture. It assesses
execution results, extracts learnings, and generates follow-up goals.

In Option C architecture, the evaluator uses an executor (Claude Code) to
perform the evaluation - everything flows through executors for consistency.
"""

from __future__ import annotations

import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.engine.base import ExecutorResult

if TYPE_CHECKING:
    from lrd.engine.base import Executor


def _answered(value: Any) -> bool | None:
    """A judge's yes, no, or silence — kept apart from each other.

    `goal_met` is tri-state on purpose: None means *not answered*, which the
    daemon falls back on rather than reading as either answer. But the check
    was `isinstance(value, bool)`, so a model replying `"true"` — a string,
    which the old prompt's `true or false` actively invited — was recorded as
    silence, and the run fell through to a weaker test than this field exists
    to replace. Recognised spellings now answer; anything else is still
    silence, which is the honest reading.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes"):
            return True
        if text in ("false", "no"):
            return False
    return None


@dataclass
class Evaluation:
    """Assessment of execution result.

    Contains the evaluator's analysis of what happened and what should
    happen next. It writes no memory: lessons are dreaming's to extract.

    Attributes:
        task_id: The task that was evaluated
        outcome_assessment: Analysis of whether the goal was achieved
        follow_up_goals: New goals generated from findings
        quality: How good the run was, 0.0-1.0 — NOT how sure the evaluator
            is. This is the number `record_goal_outcome` stores as the run's
            score, which `evolution` averages into `mean_score` and shows the
            merge judge as "outcome evidence". It was called `confidence` and
            documented as confidence in the assessment, so the Tier 2 canary
            gate was scoring runs by how certain the judge felt: a judge
            confidently sure a goal was NOT met returned 0.95 and scored that
            run near the top. `evaluation.md` now derives it from a four-part
            rubric rather than asking for a number.
        goal_met: Whether the run produced what the goal asked for. None when
            the evaluator did not say — an unanswered question, which must not
            be read as either answer.
    """

    task_id: str
    outcome_assessment: str
    follow_up_goals: list[str] = field(default_factory=list)
    quality: float = 1.0
    goal_met: bool | None = None

    def has_follow_ups(self) -> bool:
        """Check if evaluation generated follow-up goals."""
        return bool(self.follow_up_goals)


class Evaluator(ABC):
    """Abstract base class for evaluators.

    Evaluators assess execution results and extract structured information
    for learning and goal generation.
    """

    @abstractmethod
    async def evaluate(
        self,
        goal: str,
        result: ExecutorResult,
        context: dict[str, Any],
    ) -> Evaluation:
        """Evaluate an execution result.

        Args:
            goal: The original goal that was executed
            result: The execution result to evaluate
            context: Additional context (agent identity, memory, etc.)

        Returns:
            Evaluation with assessment, learnings, and follow-ups
        """
        ...

    @property
    def name(self) -> str:
        """Human-readable name — scores are only comparable per evaluator."""
        return self.__class__.__name__


class ExecutorEvaluator(Evaluator):
    """Evaluator that uses an executor (Claude Code) for evaluation.

    This is the Option C implementation - everything flows through executors.
    The evaluator invokes the executor with an evaluation goal and parses
    the structured JSON response.

    This keeps the architecture consistent: Orchestrator -> Executor for all LLM work.
    """

    def __init__(
        self,
        executor: Executor | None = None,
        executor_name: str = "claude_code",
        model: str = "haiku",  # Use haiku for evaluation - fast and cheap
        executor_config: dict[str, Any] | None = None,
    ):
        """Initialize the evaluator.

        Args:
            executor: Executor to use (if None, creates one via get_executor)
            executor_name: Name of executor to create if executor is None
            model: Model to use for evaluation (default: haiku for cost efficiency)
            executor_config: Adapter config to carry over (paths, provider, ...).
                Without it the evaluator's executor loses settings like pi_path
                and can't even start. Its model entry overrides `model`.
        """
        self._executor = executor
        self._executor_name = executor_name
        self._model = model
        self._executor_config = executor_config or {}

    def _get_executor(self) -> Executor:
        """Get or create the executor."""
        if self._executor is None:
            from lrd.engine.executors import get_executor

            config: dict[str, Any] = {"model": self._model, **self._executor_config}
            self._executor = get_executor(self._executor_name, **config)
        return self._executor

    @property
    def name(self) -> str:
        """The executor (adapter + model) this evaluator judges with."""
        try:
            return self._get_executor().name
        except Exception:
            return f"ExecutorEvaluator({self._executor_name})"

    async def evaluate(
        self,
        goal: str,
        result: ExecutorResult,
        context: dict[str, Any],
    ) -> Evaluation:
        """Evaluate execution result via executor (Claude Code)."""
        try:
            executor = self._get_executor()

            # Build evaluation goal from template
            from lrd.templates import load_prompt

            evaluation_goal = load_prompt(
                "evaluation",
                goal=goal,
                outcome=result.outcome,
                summary=result.summary,
                # The TAIL, not the head: the prompt tells the judge to judge
                # the final state, and the head of a stream-json run is init
                # metadata. Truncating from the front handed it precisely the
                # part of the run it was told to ignore.
                output=result.output[-8000:] if result.output else "(no output)",
                deliverable=context.get("deliverable", ""),
                verifier_cmd=(context.get("verifier") or {}).get("verifier", ""),
                verifier_failed=not (context.get("verifier") or {}).get("passed", True),
                verifier_output=(context.get("verifier") or {}).get("output", ""),
            )

            # Create temp work directory for evaluation
            with tempfile.TemporaryDirectory() as temp_dir:
                work_dir = Path(temp_dir)

                # Execute evaluation via executor
                eval_result = await executor.execute(
                    goal=evaluation_goal,
                    work_dir=work_dir,
                    task_id=f"eval-{result.task_id}",
                    system_prompt="You are an evaluation assistant. Respond only with valid JSON.",
                    max_turns=1,  # Single turn - just need JSON response
                    timeout=300,  # a hung evaluator must not block the orchestrator
                )

            # Parse the executor's response
            return self._parse_evaluation(result.task_id, eval_result)

        except Exception as e:
            # Return minimal evaluation on error
            return Evaluation(
                task_id=result.task_id,
                outcome_assessment=f"Evaluation failed: {e}. Execution was: {result.outcome}",
                quality=0.3,
            )

    def _parse_evaluation(self, task_id: str, eval_result: ExecutorResult) -> Evaluation:
        """Parse executor response into Evaluation.

        The summary carries the executor's final text (where the JSON answer
        lives); output is the adapter's raw protocol stream, where inner JSON
        may be escaped — so it is only the fallback.
        """
        from lrd.core.utils import extract_json

        data = extract_json(eval_result.summary) or extract_json(eval_result.output)
        if data is None:
            # If parsing fails, return minimal evaluation from result
            return Evaluation(
                task_id=task_id,
                outcome_assessment=(
                    eval_result.summary[:500] if eval_result.summary else "Parse error"
                ),
                quality=0.5,
            )

        try:
            return Evaluation(
                task_id=task_id,
                outcome_assessment=data.get("outcome_assessment", "Unknown"),
                follow_up_goals=data.get("follow_up_goals", []),
                quality=float(data.get("quality", data.get("confidence", 0.8)) or 0.0),
                goal_met=_answered(data.get("goal_met")),
            )
        except (KeyError, TypeError):
            return Evaluation(
                task_id=task_id,
                outcome_assessment=(
                    eval_result.summary[:500] if eval_result.summary else "Parse error"
                ),
                quality=0.5,
            )
