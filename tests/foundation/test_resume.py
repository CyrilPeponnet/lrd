"""A task that asked and was answered picks up where it stopped.

Control center task 3. A parked run whose adapter kept its session continues
that session with the answer; otherwise a fresh run is told the question, the
answer and what it had done before asking. Either way it continues in the same
worktree — the work it did before it asked is on that branch.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult, TranscriptEvent
from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from lrd.engine.executors.pi import PiExecutor
from lrd.federation.bbs import Task
from lrd.runtime.audit import write_transcript_events
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


def _argv_cli(work_dir: Path, name: str, emit: str = "") -> tuple[Path, Path]:
    log = work_dir / f"{name}.argv"
    path = work_dir / name
    path.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {log}\n{emit}\n')
    path.chmod(0o755)
    return path, log


def _after(log: Path, flag: str) -> list[str]:
    lines = log.read_text().splitlines()
    return [lines[i + 1] for i, line in enumerate(lines) if line == flag]


class TestTheAdaptersResume:
    async def test_claude_code_resumes_the_session_it_is_given(self, temp_dir: Path) -> None:
        cli, log = _argv_cli(
            temp_dir,
            "fake-claude",
            """echo '{"type":"result","subtype":"success","result":"ok"}'""",
        )
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        sid = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        result = await executor.execute(
            goal="g", work_dir=temp_dir, task_id="t", resume_session=sid
        )
        assert _after(log, "--resume") == [sid] and _after(log, "--session-id") == []
        assert result.metadata["session_resumable"] is True

    async def test_pi_without_sessions_cannot_resume(self, temp_dir: Path) -> None:
        cli, log = _argv_cli(temp_dir, "fake-pi")
        executor = PiExecutor(pi_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_dir, task_id="t")
        assert "--no-session" in log.read_text().splitlines()
        assert not executor.resumes_sessions and "session_resumable" not in result.metadata

    async def test_pi_with_sessions_names_one_and_resumes_it(self, temp_dir: Path) -> None:
        cli, log = _argv_cli(temp_dir, "fake-pi")
        executor = PiExecutor(pi_path=str(cli), no_session=False)
        first = await executor.execute(goal="g", work_dir=temp_dir, task_id="t")
        sid = first.metadata["session_id"]
        assert executor.resumes_sessions and first.metadata["session_resumable"]
        await executor.execute(goal="go on", work_dir=temp_dir, task_id="t", resume_session=sid)
        assert _after(log, "--session-id") == [sid, sid]
        assert "--no-session" not in log.read_text().splitlines()


class Recorder(Executor):
    def __init__(self, resumes: bool) -> None:
        super().__init__()
        self.resumes_sessions = resumes
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.calls.append({"goal": goal, **kwargs})
        return ExecutorResult(task_id=task_id, outcome="success", summary="done")


def _daemon(tmp: Path, executor: Executor, **config: Any) -> AgentDaemon:
    daemon = AgentDaemon(tmp / "data", DaemonConfig(**config))
    daemon._pool.register("fake", executor)
    daemon._pool.default = "fake"
    return daemon


def _answered(session: str = "") -> Task:
    return Task(
        task_id="t-ask",
        submitter_id="me",
        submitter_fingerprint="SHA256:x",
        goal="Plan the migration",
        context="You asked (message t-ask): keep A or B?\nA peer answered: keep A",
        peer_result="keep A",
        exchanges={"t-ask": "keep A"},
        session=session,
    )


class TestTheRunPicksUp:
    async def test_a_kept_session_is_continued_with_the_answer(self, temp_dir: Path) -> None:
        fake = Recorder(resumes=True)
        daemon = _daemon(temp_dir, fake)
        await daemon._execute_with_gate(_answered(session="sess-1"), temp_dir, "", [])
        (call,) = fake.calls
        assert call["resume_session"] == "sess-1"
        assert "keep A" in call["goal"] and "Plan the migration" not in call["goal"]

    async def test_without_one_the_run_is_told_what_it_had_done(self, temp_dir: Path) -> None:
        fake = Recorder(resumes=False)
        daemon = _daemon(temp_dir, fake)
        write_transcript_events(
            daemon.data_path,
            "t-ask",
            [TranscriptEvent(kind="tool_call", role="assistant", text="", tool="read_plan")],
        )
        await daemon._execute_with_gate(_answered(session="sess-1"), temp_dir, "", [])
        (call,) = fake.calls
        assert "resume_session" not in call
        goal = call["goal"]
        assert "Plan the migration" in goal and "keep A or B?" in goal and "keep A" in goal
        assert "read_plan" in goal  # the steps before it asked

    async def test_a_task_never_answered_runs_as_before(self, temp_dir: Path) -> None:
        fake = Recorder(resumes=True)
        daemon = _daemon(temp_dir, fake)
        task = Task(task_id="t", submitter_id="me", submitter_fingerprint="x", goal="do it")
        await daemon._execute_with_gate(task, temp_dir, "", [])
        assert fake.calls[0]["goal"] == "do it" and "resume_session" not in fake.calls[0]


class TestParkingKeepsTheSession:
    def test_park_records_it(self, temp_dir: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(temp_dir / "data", "me", "SHA256:x")
        task = bbs.submit_task(temp_dir / "data", goal="g").value
        bbs.approve_task(task.task_id)
        bbs.claim_task(task.task_id)
        assert bbs.park_for_peer(task.task_id, session="sess-9").success
        assert bbs.get_task(task.task_id).value.session == "sess-9"


class TestTheWorkBeforeAskingIsKept:
    def test_a_resumed_task_keeps_its_worktree(self, temp_dir: Path) -> None:
        repo = temp_dir / "repo"
        repo.mkdir()
        for cmd in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", *cmd], cwd=repo, check=True)
        daemon = _daemon(temp_dir, Recorder(resumes=False), target_repo=str(repo))
        task = Task(task_id="t-w", submitter_id="me", submitter_fingerprint="x", goal="g")

        work, branch, base = daemon._task_workspace(task)
        (work / "half.txt").write_text("done before asking")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "half"], cwd=work, check=True)

        task.exchanges = {"t-w": "the answer"}
        again, branch2, base2 = daemon._task_workspace(task)
        assert again == work and branch2 == branch and base2 == base
        assert (again / "half.txt").exists()

        task.exchanges = {}  # an ordinary re-run still starts clean
        fresh, _, _ = daemon._task_workspace(task)
        assert not (fresh / "half.txt").exists()
