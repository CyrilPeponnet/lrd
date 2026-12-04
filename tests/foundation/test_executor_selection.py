"""Which profile runs a task: the task's choice, then the policy, then the default."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path


def _daemon(tmp: Path, policy: str = "llm"):
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True)
    return AgentDaemon(
        data,
        DaemonConfig(
            executors={"cheap": {"adapter": "pi"}, "capable": {"adapter": "claude_code"}},
            executor="cheap",
            executor_policy=policy,
        ),
    )


def _task(executor: str = ""):
    from lrd.federation.queue import Task

    return Task(
        task_id="t-1",
        submitter_id="a",
        submitter_fingerprint="f",
        goal="review the auth module",
        executor=executor,
    )


def test_the_task_names_its_own_profile(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)
    assert asyncio.run(daemon._select_executor(_task("capable"))) == "capable"


def test_the_llm_policy_picks_from_the_pool(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)

    async def judge(prompt: str, name: str) -> str:  # noqa: ARG001
        return json.dumps({"executor": "capable", "reason": "needs the stronger model"})

    daemon._run_judge = judge  # type: ignore[method-assign]
    assert asyncio.run(daemon._select_executor(_task())) == "capable"


def test_a_failed_selection_falls_back_to_the_default(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)

    async def broken(prompt: str, name: str) -> str:  # noqa: ARG001
        raise RuntimeError("judge endpoint down")

    daemon._run_judge = broken  # type: ignore[method-assign]
    assert asyncio.run(daemon._select_executor(_task())) == "cheap"


def test_an_unknown_choice_falls_back_to_the_default(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)

    async def judge(prompt: str, name: str) -> str:  # noqa: ARG001
        return json.dumps({"executor": "gpt-imaginary"})

    daemon._run_judge = judge  # type: ignore[method-assign]
    assert asyncio.run(daemon._select_executor(_task())) == "cheap"


def test_a_judges_yes_or_no_however_spelled() -> None:
    """`"false"` is a non-empty string and truthy: read naively it took the
    wrong branch and silently kept work that should have gone to a peer."""
    from lrd.runtime.orchestration.fleet import _as_bool

    assert _as_bool("false", default=True) is False
    assert _as_bool(" Yes ", default=False) is True
    assert _as_bool(False, default=True) is False
    assert _as_bool(None, default=True) is True
    assert _as_bool("maybe", default=False) is False
