"""A call the provider refused is not evidence about the harness.

`runtime/replay.py` has filtered on `usage.provider_error` since it was
written. Three other places read the same runs and did not: the Tier 2
aggregates in `capabilities/evolution.py`, the self-repair triage in
`runtime/daemon.py`, and — underneath both — `engine/executors/claude_code.py`,
which never set the field at all, so on the default executor the filter had
nothing to filter.

That is how 61 of 65 runs in one campaign carried a rate limit into the
aggregates as if they were results. Measured again on 2026-09-29, when the
model endpoint vanished mid-run: four attempts timed out, the task recorded a
failure with no commits, and a judge call about a run that never happened was
one step away.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _envelope(**over) -> str:
    base = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "done",
        "num_turns": 4,
        "session_id": "s1",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    return json.dumps({**base, **over})


class TestTheAdapterSaysWhenTheProviderRefused:
    def _usage(self, stdout: str, code: int = 0) -> dict:
        from lrd.engine.executors.claude_code import ClaudeCodeExecutor

        result = ClaudeCodeExecutor()._parse_result(stdout.encode(), b"", "t-1", code)
        return result.metadata.get("usage") or {}

    def test_a_refusal_before_the_first_turn_is_flagged(self) -> None:
        # The model was never given a turn, so nothing it did is evidence.
        usage = self._usage(
            _envelope(is_error=True, subtype="error", num_turns=0, result="Request timed out.")
        )
        assert usage["provider_error"]

    def test_a_rate_limit_is_flagged_even_with_turns(self) -> None:
        usage = self._usage(
            _envelope(
                is_error=True,
                subtype="error",
                num_turns=3,
                result="API Error: 429 rate_limit_error",
            )
        )
        assert "429" in usage["provider_error"]

    def test_an_ordinary_task_failure_is_not_flagged(self) -> None:
        # The executor ran, tried, and failed. That is a result.
        usage = self._usage(
            _envelope(
                is_error=True,
                subtype="error",
                num_turns=7,
                result="the tests still fail after three attempts",
            )
        )
        assert usage["provider_error"] == ""

    def test_a_success_is_never_flagged(self) -> None:
        assert self._usage(_envelope())["provider_error"] == ""

    def test_the_word_timeout_alone_does_not_flag_a_real_run(self) -> None:
        """A false positive here silently drops a real result, which is worse
        than the contamination. A task about timeouts is not a provider error."""
        usage = self._usage(
            _envelope(
                is_error=True,
                subtype="error",
                num_turns=9,
                result="the connection timeout in the client is wrong",
            )
        )
        assert usage["provider_error"] == ""


class TestNothingDownstreamCountsIt:
    def test_the_aggregates_skip_it(self, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import (
            Experiment,
            load_experiments,
            record_goal_outcome,
            save_experiments,
        )

        save_experiments(
            tmp_path,
            {
                "exp": Experiment(
                    name="exp",
                    branch="b",
                    base_branch="main",
                    worktree=str(tmp_path / "w"),
                    data_rel="data",
                    hypothesis="h",
                )
            },
        )

        record_goal_outcome(
            tmp_path,
            None,
            0.5,
            False,
            usage={"tool_calls": 0, "provider_error": "429 rate_limit_error"},
        )
        exp = load_experiments(tmp_path)["exp"]
        assert exp.baseline_goals == 0, "a refused call made the baseline look free"

        record_goal_outcome(tmp_path, None, 0.9, True, usage={"tool_calls": 12})
        assert load_experiments(tmp_path)["exp"].baseline_goals == 1

    def test_triage_does_not_ask_about_a_run_that_never_happened(self, tmp_path: Path) -> None:
        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())

        refused = ExecutorResult(
            task_id="t",
            outcome="failure",
            summary="provider rejected the call",
            metadata={"usage": {"tool_calls": 0, "provider_error": "Request timed out."}},
        )
        assert daemon._worth_triaging(refused) is False

        # The same failure, with the model actually having run.
        real = ExecutorResult(
            task_id="t",
            outcome="failure",
            summary="broke",
            metadata={"usage": {"tool_calls": 9, "provider_error": ""}},
        )
        assert daemon._worth_triaging(real) is True


@pytest.mark.parametrize("field", ["provider_error"])
def test_replay_and_the_aggregates_now_read_the_same_field(field: str) -> None:
    """They diverged for a month because only one of them named it."""
    import inspect

    from lrd.capabilities import evolution
    from lrd.runtime import replay

    assert field in inspect.getsource(replay)
    assert field in inspect.getsource(evolution)
