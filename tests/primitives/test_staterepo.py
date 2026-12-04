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

    def test_the_data_repo_learns_to_ignore_it(self, tmp_path: Path) -> None:
        # An instance made before the state repo: its data .gitignore lacks the line.
        (tmp_path / ".gitignore").write_text("/memory/\n/workspace/\n")
        staterepo.ensure(tmp_path)
        staterepo.ensure(tmp_path)  # idempotent
        assert (tmp_path / ".gitignore").read_text().splitlines().count("/.bbs/") == 1

    def test_moves_the_old_run_log_in(self, tmp_path: Path) -> None:
        old = tmp_path / "workspace" / "logs" / "daemon.jsonl"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"event": "outcome", "task_id": "old"}) + "\n")

        staterepo.ensure(tmp_path, migrate=True)

        assert not old.exists()
        assert [e["task_id"] for e in runlog.read(tmp_path)] == ["old"]

    def test_an_old_log_goes_in_front_of_a_newer_one(self, tmp_path: Path) -> None:
        old = tmp_path / "workspace" / "logs" / "daemon.jsonl"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"event": "outcome", "task_id": "old"}))  # no newline
        runlog.append(tmp_path, "outcome", "new")

        staterepo.ensure(tmp_path, migrate=True)

        assert [e["task_id"] for e in runlog.read(tmp_path)] == ["old", "new"]


class TestSnapshot:
    def test_commits_a_change_and_nothing_when_nothing_changed(self, tmp_path: Path) -> None:
        staterepo.ensure(tmp_path)
        runlog.append(tmp_path, "outcome", "t1")

        first = staterepo.snapshot(tmp_path)
        again = staterepo.snapshot(tmp_path)

        assert first.success and first.value
        assert again.success and again.value == ""
        assert "runlog.jsonl" in _git(staterepo.root(tmp_path), "ls-files")

    def test_without_a_repo_it_fails_rather_than_creating_one(self, tmp_path: Path) -> None:
        assert not staterepo.snapshot(tmp_path).success
        assert not (tmp_path / ".bbs" / ".git").exists()
