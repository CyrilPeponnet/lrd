"""Tests for the Claude Code executor's git-derived files_modified."""

import subprocess
from pathlib import Path

from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from tests.engine.test_contract import assert_satisfies_contract

SUCCESS_JSON = (
    '{"type":"result","subtype":"success","is_error":false,' '"result":"done","session_id":"abc"}'
)


def _fake_cli(work_dir: Path, script: str) -> Path:
    """A stand-in `claude` CLI: runs `script` in cwd, then emits success JSON.

    Written inside work_dir (not a shared tmp path) so parallel test runs
    can't collide, and so the script file itself is present in both the
    before- and after-execution git snapshots and cancels out of the diff.
    """
    path = work_dir / "fake-claude"
    path.write_text(f"#!/bin/sh\n{script}\necho '{SUCCESS_JSON}'\n")
    path.chmod(0o755)
    return path


class TestGitSnapshot:
    """Pure snapshot/diff helpers, no subprocess spawn needed."""

    def test_non_git_dir_returns_none(self, temp_dir: Path) -> None:
        assert ClaudeCodeExecutor._git_snapshot(temp_dir) is None

    def test_clean_repo_returns_empty_snapshot(self, temp_repo: Path) -> None:
        assert ClaudeCodeExecutor._git_snapshot(temp_repo) == {}

    def test_untracked_and_modified_paths_reported(self, temp_repo: Path) -> None:
        (temp_repo / "tracked.txt").write_text("v1")
        subprocess.run(["git", "add", "tracked.txt"], cwd=temp_repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "add tracked"], cwd=temp_repo, capture_output=True, check=True
        )

        (temp_repo / "tracked.txt").write_text("v2")
        (temp_repo / "untracked.txt").write_text("new")

        snapshot = ClaudeCodeExecutor._git_snapshot(temp_repo)
        assert snapshot == {"tracked.txt": " M", "untracked.txt": "??"}

    def test_diff_snapshots_excludes_unchanged_and_none_before(self) -> None:
        before = {"stale.txt": "??"}
        after = {"stale.txt": "??", "new.txt": "??", "tracked.txt": " M"}
        assert ClaudeCodeExecutor._diff_snapshots(before, after) == ["new.txt", "tracked.txt"]
        assert ClaudeCodeExecutor._diff_snapshots(None, after) == sorted(after)

    def test_diff_snapshots_none_after_is_not_a_repo(self) -> None:
        assert ClaudeCodeExecutor._diff_snapshots({"a": "??"}, None) == []


class TestFilesModifiedIntegration:
    """files_modified end-to-end through execute() with a stand-in CLI."""

    async def test_new_and_changed_files_reported(self, temp_repo: Path) -> None:
        (temp_repo / "tracked.txt").write_text("v1")
        subprocess.run(["git", "add", "tracked.txt"], cwd=temp_repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "add tracked"], cwd=temp_repo, capture_output=True, check=True
        )

        cli = _fake_cli(temp_repo, "echo v2 > tracked.txt\necho created > new_file.txt")
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_repo, task_id="t1")

        assert result.is_success()
        assert result.files_modified == ["new_file.txt", "tracked.txt"]

    async def test_preexisting_dirty_file_excluded_when_untouched(self, temp_repo: Path) -> None:
        (temp_repo / "already_dirty.txt").write_text("stale, predates this run")

        cli = _fake_cli(temp_repo, "echo created > new_file.txt")
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_repo, task_id="t1")

        assert result.files_modified == ["new_file.txt"]

    async def test_non_git_work_dir_yields_no_files_modified(self, temp_dir: Path) -> None:
        cli = _fake_cli(temp_dir, "echo created > new_file.txt")
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_dir, task_id="t1")

        assert result.is_success()
        assert result.files_modified == []

    async def test_no_changes_yields_empty_files_modified(self, temp_repo: Path) -> None:
        cli = _fake_cli(temp_repo, "")
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_repo, task_id="t1")

        assert result.is_success()
        assert result.files_modified == []

    async def test_timeout_still_reports_files_touched_before_kill(self, temp_repo: Path) -> None:
        cli = temp_repo / "hung-claude"
        cli.write_text("#!/bin/sh\necho created > new_file.txt\nsleep 30\n")
        cli.chmod(0o755)

        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await executor.execute(goal="g", work_dir=temp_repo, task_id="t1", timeout=0.5)

        assert result.is_failure()
        assert result.metadata.get("error") == "timeout"
        assert result.files_modified == ["new_file.txt"]

    async def test_satisfies_contract_in_git_repo(self, temp_repo: Path) -> None:
        cli = _fake_cli(temp_repo, "echo created > new_file.txt")
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        result = await assert_satisfies_contract(executor, temp_repo)
        assert result.files_modified == ["new_file.txt"]


class TestSessionIdIsPerExecution:
    """A task that runs twice must not ask for the same session twice.

    Claude Code refuses a session id it has already seen. The id was
    `uuid5(NAMESPACE_DNS, task_id)` — a pure function of the task — so the
    second run of any task died at startup with "Session ID is already in
    use". Not an edge case: a daemon killed mid-task re-queues it with the
    same id (`requeue_running_tasks`), so an orphaned task could never
    succeed again, and every `lrd run` after the first failed back when the
    id was the constant "cli-run".
    """

    async def _session_ids(self, work_dir: Path, task_id: str, **kwargs: object) -> list[str]:
        """Run twice through a fake CLI that records the `--session-id` it got."""
        log = work_dir / "argv.log"
        cli = _fake_cli(work_dir, f'printf "%s\\n" "$@" >> {log}')
        executor = ClaudeCodeExecutor(claude_path=str(cli))
        for _ in range(2):
            await executor.execute(
                goal="g", work_dir=work_dir, task_id=task_id, system_prompt="", **kwargs
            )
        lines = log.read_text().splitlines()
        return [lines[i + 1] for i, line in enumerate(lines) if line == "--session-id"]

    async def test_two_runs_of_one_task_get_different_sessions(self, temp_dir: Path) -> None:
        first, second = await self._session_ids(temp_dir, "task-1")
        assert first != second

    async def test_each_one_is_a_uuid(self, temp_dir: Path) -> None:
        import uuid

        for value in await self._session_ids(temp_dir, "task-1"):
            uuid.UUID(value)  # raises if it is not

    async def test_an_explicit_session_id_is_honoured(self, temp_dir: Path) -> None:
        # Determinism stays available to anyone who asks for it by name.
        wanted = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        got = await self._session_ids(temp_dir, "task-1", session_id=wanted)
        assert got == [wanted, wanted]
