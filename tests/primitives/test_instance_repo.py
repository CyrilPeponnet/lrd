"""One repo per instance: memory and state as orphan branches checked out as worktrees."""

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
    (data / ".gitignore").write_text("/memory/\n/workspace/\n/.bbs/\n")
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
        staterepo.ensure(instance)
        runlog.append(instance, "outcome", "t1")
        assert staterepo.snapshot(instance).value

        assert "runlog/" in _git(home, "ls-tree", "-r", "--name-only", "state")
        assert "runlog/" not in _git(home, "ls-tree", "-r", "--name-only", "main")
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

    def test_files_already_on_disk_are_never_moved_or_overwritten(self, instance: Path) -> None:
        board = instance / ".bbs" / "tasks" / "pending"
        board.mkdir(parents=True)
        (board / "t1.json").write_text("{}")

        with pytest.raises(RuntimeError, match="refusing"):
            staterepo.ensure(instance)

        assert (board / "t1.json").read_text() == "{}"

    def test_a_data_dir_its_repo_ignores_is_not_an_instance(self, tmp_path: Path) -> None:
        """A dev instance inside the framework checkout must not turn the
        framework into the instance repo."""
        framework = tmp_path / "framework"
        framework.mkdir()
        _git(framework, "init", "-q", "-b", "main")
        (framework / ".gitignore").write_text("/data/\n")
        data = framework / "data"
        data.mkdir()

        base = memory.ensure_repo(data)

        assert instance_repo.root(data) is None
        assert (base / ".git").is_dir()
        assert "memory" not in _branches(framework)

    @pytest.mark.parametrize("pattern", ["data/*", "/data/**", "data/"])
    def test_every_way_of_ignoring_the_data_dir_counts(self, tmp_path: Path, pattern: str) -> None:
        """Catches: `data/*` ignoring what is in the directory and not the
        directory, so the framework became the instance repo anyway."""
        framework = tmp_path / "framework"
        framework.mkdir()
        _git(framework, "init", "-q", "-b", "main")
        (framework / ".gitignore").write_text(pattern + "\n")
        data = framework / "data"
        data.mkdir()

        assert instance_repo.root(data) is None

    def test_without_an_instance_repo_it_stays_standalone(self, tmp_path: Path) -> None:
        base = memory.ensure_repo(tmp_path)
        assert (base / ".git").is_dir()
