"""The state repo: the board, trust, people and run log under git."""

import json
import subprocess
from pathlib import Path

from lrd.core import runlog, staterepo


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


class TestEnsure:
    def test_creates_a_repo_that_ignores_host_local_files(self, tmp_path: Path) -> None:
        base = staterepo.ensure(tmp_path)
        (base / "locks").mkdir()
        (base / "locks" / "t1.lock").write_text("")
        (base / "tasks").mkdir()
        (base / "tasks" / "t1.tmp").write_text("{")
        (base / "tasks" / "t1.json").write_text("{}")

        assert staterepo.snapshot(tmp_path).value
        tracked = _git(base, "ls-files").split()
        assert "tasks/t1.json" in tracked
        assert not any(p.startswith("locks/") or p.endswith(".tmp") for p in tracked)


class TestSnapshot:
    def test_commits_a_change_and_nothing_when_nothing_changed(self, tmp_path: Path) -> None:
        staterepo.ensure(tmp_path)
        runlog.append(tmp_path, "outcome", "t1")

        first = staterepo.snapshot(tmp_path)
        again = staterepo.snapshot(tmp_path)

        assert first.success and first.value
        assert again.success and again.value == ""
        assert "runlog/" in _git(staterepo.root(tmp_path), "ls-files")

    def test_without_a_repo_it_fails_rather_than_creating_one(self, tmp_path: Path) -> None:
        assert not staterepo.snapshot(tmp_path).success
        assert not (tmp_path / ".bbs" / ".git").exists()


class TestRunLogByDay:
    def test_a_finished_day_never_changes_again(self, tmp_path: Path) -> None:
        """Catches: one ever-growing file, stored whole again at every snapshot."""
        from datetime import UTC, datetime, timedelta

        yesterday = runlog.path(tmp_path, datetime.now(UTC) - timedelta(days=1))
        yesterday.parent.mkdir(parents=True)
        yesterday.write_text(json.dumps({"event": "outcome", "task_id": "old"}) + "\n")
        before = yesterday.read_text()

        runlog.append(tmp_path, "outcome", "new")

        assert yesterday.read_text() == before
        assert [r["task_id"] for r in runlog.read(tmp_path, "outcome")] == ["old", "new"]

    def test_a_half_written_line_is_skipped(self, tmp_path: Path) -> None:
        runlog.append(tmp_path, "outcome", "t1")
        with runlog.path(tmp_path).open("a") as f:
            f.write('{"event": "outc')
        assert [r["task_id"] for r in runlog.read(tmp_path)] == ["t1"]
