"""One repo per instance: memory and state as orphan branches checked out as worktrees."""

import json
import subprocess
from pathlib import Path

import pytest

from lrd.capabilities import memory
from lrd.core import instance_repo, runlog, staterepo


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    """An instance repo with a harness commit on main; returns its data dir."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@lrd.local")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    data = tmp_path / "data"
    data.mkdir()
    (data / "agent.md").write_text("# agent\n")
    (data / ".gitignore").write_text("/memory/\n/workspace/\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "genesis")
    return data


def _branches(home: Path) -> set[str]:
    return set(_git(home, "for-each-ref", "refs/heads", "--format=%(refname:short)").split())


class TestOneRepo:
    def test_memory_and_state_are_branches_of_the_instance_repo(self, instance: Path) -> None:
        home = instance.parent
        memory.ensure_repo(instance)
        staterepo.ensure(instance)

        assert {"main", "memory", "state"} <= _branches(home)
        assert (instance / "memory" / ".git").is_file()
        assert (instance / ".bbs" / ".git").is_file()

    def test_histories_do_not_mix(self, instance: Path) -> None:
        home = instance.parent
        staterepo.ensure(instance, migrate=True)
        runlog.append(instance, "outcome", "t1")
        assert staterepo.snapshot(instance).value

        assert "runlog.jsonl" in _git(home, "ls-tree", "-r", "--name-only", "state")
        assert "runlog.jsonl" not in _git(home, "ls-tree", "-r", "--name-only", "main")
        no_common_ancestor = subprocess.run(["git", "merge-base", "main", "state"], cwd=home)
        assert no_common_ancestor.returncode == 1
        assert _git(home, "status", "--porcelain") == ""  # nothing leaks onto main

    def test_strays_are_ignored_without_hiding_the_harness_readme(self, instance: Path) -> None:
        home = instance.parent
        base = memory.ensure_repo(instance)
        (base / "scratch.md").write_text("pi left this")
        (home / "README.md").write_text("# instance\n")

        assert "scratch.md" not in _git(base, "status", "--porcelain")
        assert "README.md" in _git(home, "status", "--porcelain")

    def test_files_already_on_the_board_are_kept(self, instance: Path) -> None:
        board = instance / ".bbs" / "tasks" / "pending"
        board.mkdir(parents=True)
        (board / "t1.json").write_text("{}")

        staterepo.ensure(instance)
        staterepo.snapshot(instance)

        assert (board / "t1.json").read_text() == "{}"
        assert "tasks/pending/t1.json" in _git(instance / ".bbs", "ls-files")

    def test_without_an_instance_repo_it_stays_standalone(self, tmp_path: Path) -> None:
        base = memory.ensure_repo(tmp_path)
        assert (base / ".git").is_dir()


class TestMigration:
    def _standalone_memory(self, data: Path) -> Path:
        base = data / "memory"
        base.mkdir()
        _git(base, "init", "-q", "-b", "main")
        _git(base, "config", "user.email", "t@lrd.local")
        _git(base, "config", "user.name", "t")
        _git(base, "config", "commit.gpgsign", "false")
        (base / "MEMORY.md").write_text("# Memory\n")
        _git(base, "add", "-A")
        _git(base, "commit", "-q", "-m", "learn: one")
        _git(base, "branch", "archive/mem-1")
        (base / "MEMORY.md").write_text("# Memory\n- uncommitted\n")
        return base

    def test_a_standalone_repo_joins_with_its_history(self, instance: Path) -> None:
        home = instance.parent
        self._standalone_memory(instance)

        memory.ensure_repo(instance)  # no migrate: left alone
        assert (instance / "memory" / ".git").is_dir()

        memory.ensure_repo(instance, migrate=True)

        assert (instance / "memory" / ".git").is_file()
        assert "learn: one" in _git(home, "log", "--format=%s", "memory")
        assert "archive/mem-1" in _branches(home)
        assert "- uncommitted" in (instance / "memory" / "MEMORY.md").read_text()
        assert list((instance / "workspace" / "migrated").iterdir())

    def test_a_repo_with_a_live_worktree_waits(self, instance: Path, tmp_path: Path) -> None:
        base = self._standalone_memory(instance)
        _git(base, "worktree", "add", "-q", str(tmp_path / "trial"), "-b", "mem/trial")

        memory.ensure_repo(instance, migrate=True)

        assert (instance / "memory" / ".git").is_dir()

    def test_workspace_state_moves_onto_the_state_branch(self, instance: Path) -> None:
        workspace = instance / "workspace"
        (workspace / "evolution").mkdir(parents=True)
        (workspace / "evolution" / "watches.json").write_text('{"x": {}}')
        (workspace / "logs").mkdir()
        (workspace / "logs" / "daemon.jsonl").write_text(json.dumps({"task_id": "old"}))
        runlog.append(instance, "outcome", "new")

        staterepo.ensure(instance, migrate=True)

        assert (instance / ".bbs" / "evolution" / "watches.json").read_text() == '{"x": {}}'
        assert [e["task_id"] for e in runlog.read(instance)] == ["old", "new"]
        assert not (workspace / "logs" / "daemon.jsonl").exists()

    def test_idempotent(self, instance: Path) -> None:
        self._standalone_memory(instance)
        for _ in range(2):
            memory.ensure_repo(instance, migrate=True)
            staterepo.ensure(instance, migrate=True)
        assert instance_repo.is_worktree(instance / "memory")
        assert (instance / ".gitignore").read_text().splitlines().count("/.bbs/") == 1
