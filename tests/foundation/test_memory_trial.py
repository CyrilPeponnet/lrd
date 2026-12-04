"""A dream under trial, through the daemon: routing, the arm's prompt, the verdict."""

from __future__ import annotations

import asyncio
from pathlib import Path

from lrd.capabilities.maintenance import load_trial, merge_memory_job, start_memory_job
from lrd.capabilities.memory import add_entry, entries
from lrd.core import git, runlog


def _daemon(tmp: Path, **cfg):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    add_entry(data, "Main memory says rebase before pushing", file="procedures/git")
    return AgentDaemon(data, DaemonConfig(enable_evolution=False, **cfg))


def _task(goal: str = "rebase or squash before pushing the branch"):
    from lrd.federation.queue import Task

    return Task(task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal=goal)


def _open_trial(data: Path) -> None:
    job = start_memory_job(data, "dream").value
    assert job is not None
    (job.worktree / "procedures" / "git.md").write_text(
        "# git\n\n- Trial memory says squash before pushing [source: task:x; added: 2026-10-07]\n"
    )
    git.commit("dream: reword", cwd=job.worktree)
    assert merge_memory_job(data, job, trigger="task:d1", trial_pairs=3).value.trial


class TestRouting:
    def test_a_trial_pairs_ordinary_work_even_without_evolution(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path)
        assert daemon._paired_arms_wanted(_task(), []) is False
        _open_trial(daemon.data_path)
        assert daemon._paired_arms_wanted(_task(), []) is True
        # Never a system job, never a tournament
        from lrd.federation.queue import Task

        dream = Task(
            task_id="t-2",
            submitter_id="a",
            submitter_fingerprint="f",
            goal="g",
            source="maintenance:dream",
        )
        assert daemon._paired_arms_wanted(dream, []) is False
        assert daemon._paired_arms_wanted(_task(), ["a", "b"]) is False


class TestTheArmsPrompt:
    def test_the_trial_arm_reads_the_dreams_memory_and_logs_no_usage(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path)
        _open_trial(daemon.data_path)
        trial = load_trial(daemon.data_path)
        assert trial is not None

        main = daemon._build_system_prompt(_task())
        arm = daemon._build_system_prompt(_task(), memory_dir=trial.worktree)
        assert "rebase before pushing" in main and "squash" not in main
        assert "squash before pushing" in arm and "rebase" not in arm
        # Only the main arm's usage counts toward what main memory may forget
        assert len(runlog.read(daemon.data_path, "memory_used")) == 1


class TestTheVerdict:
    def _pairs(self, data: Path, n: int, base_calls: int, arm_calls: int) -> None:
        for i in range(n):
            tid = f"p{i}"
            runlog.append(
                data, "outcome", tid, verified=True, usage={"tool_calls": base_calls + i % 2}
            )
            runlog.append(
                data,
                "paired_arm",
                tid,
                harness="memory:d1",
                verified=True,
                tool_calls=arm_calls + i % 2,
            )

    def test_a_dream_that_costs_calls_for_nothing_is_discarded(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path)
        _open_trial(daemon.data_path)
        self._pairs(daemon.data_path, 3, base_calls=5, arm_calls=7)
        asyncio.run(daemon._maybe_close_trial())
        assert load_trial(daemon.data_path) is None
        assert not any("squash" in e.text for e in entries(daemon.data_path))
        (event,) = runlog.read(daemon.data_path, "memory_trial")
        assert event["verdict"] == "discarded"

    def test_a_dream_that_is_not_worse_merges(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path)
        _open_trial(daemon.data_path)
        self._pairs(daemon.data_path, 2, base_calls=5, arm_calls=5)
        asyncio.run(daemon._maybe_close_trial())
        assert load_trial(daemon.data_path) is not None  # 2 of 3 pairs: wait
        self._pairs(daemon.data_path, 3, base_calls=5, arm_calls=5)
        asyncio.run(daemon._maybe_close_trial())
        assert load_trial(daemon.data_path) is None
        assert any("squash" in e.text for e in entries(daemon.data_path))
