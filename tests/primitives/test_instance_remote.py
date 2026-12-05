"""Pushing an instance: which branches, how, and when."""

import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from lrd.capabilities import memory
from lrd.core import instance_remote, instance_repo, staterepo
from lrd.core.instance_remote import Debounce


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _refs(bare: Path) -> set[str]:
    return set(_git(bare, "for-each-ref", "--format=%(refname:short)").split())


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    home = tmp_path / "a-01"
    home.mkdir()
    _git(home, "init", "-q", "-b", "main")
    _git(home, "config", "user.email", "t@lrd.local")
    _git(home, "config", "user.name", "t")
    _git(home, "config", "commit.gpgsign", "false")
    data = home / "data"
    data.mkdir()
    (data / "agent.md").write_text("# agent\n")
    (data / ".gitignore").write_text("/memory/\n/workspace/\n/.bbs/\n")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "genesis")
    memory.ensure_repo(data)
    staterepo.ensure(data)
    return data


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


class TestDebounce:
    def test_waits_for_quiet(self) -> None:
        d = Debounce(quiet=30, ceiling=300)
        assert not d.due("a", 0)
        assert not d.due("a", 29)
        assert d.due("a", 30)

    def test_a_steady_stream_is_pushed_at_the_ceiling(self) -> None:
        d = Debounce(quiet=30, ceiling=300)
        due = [t for t in range(0, 301, 10) if d.due(f"s{t}", t)]  # a change every 10 s
        assert due == [300]

    def test_nothing_new_is_not_pushed_again(self) -> None:
        d = Debounce(quiet=30, ceiling=300)
        assert d.due("a", 0) is False and d.due("a", 30)
        d.pushed("a")
        assert not d.due("a", 1000)

    def test_a_failure_retries_after_a_quiet_period_not_every_tick(self) -> None:
        d = Debounce(quiet=30, ceiling=300)
        d.due("a", 0)
        assert d.due("a", 30)
        d.failed(31)
        assert not d.due("a", 40)
        assert d.due("a", 61)


class TestPush:
    def test_every_branch_arrives(self, instance: Path, bare: Path) -> None:
        home = instance.parent
        (instance / "memory" / "MEMORY.md").write_text("# Memory\n- the build needs make\n")
        memory._commit(instance, "learn: make")
        _git(home, "branch", "evolve/faster")

        result = instance_remote.push(home, str(bare))

        assert result.success, result.error
        assert {"main", "memory", "state", "evolve/faster"} <= _refs(bare)
        assert "the build needs make" in _git(bare, "show", "memory:MEMORY.md")

    def test_a_retired_experiment_is_pruned(self, instance: Path, bare: Path) -> None:
        home = instance.parent
        _git(home, "branch", "evolve/x")
        instance_remote.push(home, str(bare))
        _git(home, "branch", "-m", "evolve/x", "archive/x")

        instance_remote.push(home, str(bare))

        assert "evolve/x" not in _refs(bare) and "archive/x" in _refs(bare)

    def test_another_host_s_commits_are_never_forced_over(
        self, instance: Path, bare: Path, tmp_path: Path
    ) -> None:
        home = instance.parent
        instance_remote.push(home, str(bare))
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        _git(
            other,
            "-c",
            "user.email=o@x",
            "-c",
            "user.name=o",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "elsewhere",
        )
        _git(other, "push", "-q", "origin", "main")
        (home / "README.md").write_text("here\n")
        _git(home, "add", "README.md")
        _git(home, "commit", "-q", "-m", "here")

        result = instance_remote.push(home, str(bare))

        assert not result.success and "another host" in (result.error or "")
        assert _git(bare, "log", "-1", "--format=%s", "main") == "elsewhere"

    def test_a_server_refusal_is_not_another_host(self, instance: Path, bare: Path) -> None:
        hook = bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'quota exceeded' >&2\nexit 1\n")
        hook.chmod(0o755)

        result = instance_remote.push(instance.parent, str(bare))

        assert not result.success
        assert not (result.error or "").startswith(instance_remote.SUPERSEDED)


class TestTranscripts:
    def test_a_snapshot_with_no_history(self, instance: Path, bare: Path) -> None:
        home = instance.parent
        runs = instance / "workspace" / "transcripts"
        runs.mkdir(parents=True)
        (runs / "t1.jsonl").write_text("{}\n")
        first = instance_remote.snapshot_transcripts(home, [runs / "t1.jsonl"])
        assert instance_remote.snapshot_transcripts(home, [runs / "t1.jsonl"]) == first

        (runs / "t2.jsonl").write_text("{}\n")
        instance_remote.snapshot_transcripts(home, [runs / "t1.jsonl", runs / "t2.jsonl"])
        instance_remote.push(home, str(bare))

        assert _git(bare, "ls-tree", "--name-only", "transcripts").split() == [
            "t1.jsonl",
            "t2.jsonl",
        ]
        assert _git(bare, "rev-list", "--count", "transcripts") == "1"

    def test_the_working_set_keeps_parked_tasks_and_the_most_recent(self, instance: Path) -> None:
        from lrd.runtime.audit import transcript_working_set

        runs = instance / "workspace" / "transcripts"
        runs.mkdir(parents=True)
        for i, name in enumerate(["parked", "old", "new"]):
            (runs / f"{name}.jsonl").write_text("{}\n")
            os.utime(runs / f"{name}.jsonl", (time.time() + i, time.time() + i))
        parked = instance / ".bbs" / "tasks" / "running"
        parked.mkdir(parents=True)
        (parked / "parked.json").write_text("{}")

        chosen = {p.stem for p in transcript_working_set(instance, keep=1)}

        assert chosen == {"new", "parked"}


class TestCopiedInstance:
    def test_an_absolute_link_is_repaired_to_point_at_the_copy(self, tmp_path: Path) -> None:
        home = tmp_path / "abs"
        home.mkdir()
        _git(home, "init", "-q", "-b", "main")
        _git(home, "config", "user.email", "t@lrd.local")
        _git(home, "config", "user.name", "t")
        (home / "data").mkdir()
        _git(home, "commit", "-q", "--allow-empty", "-m", "genesis")
        _git(home, "branch", "memory")
        _git(
            home,
            "-c",
            "worktree.useRelativePaths=false",
            "worktree",
            "add",
            "-q",
            str(home / "data" / "memory"),
            "memory",
        )
        copy = tmp_path / "copy"
        shutil.copytree(home, copy, symlinks=True)

        instance_repo.attach(copy / "data", "memory", "memory")

        common = _git(
            copy / "data" / "memory", "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        assert Path(common).resolve() == (copy / ".git").resolve()


class TestDaemon:
    def test_refuses_the_fleet_remote(self, instance: Path, bare: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        config = DaemonConfig(
            instance_remote=str(bare), connectors={"fleet": {"remote": str(bare)}}
        )
        daemon = AgentDaemon(instance, config)

        asyncio.run(daemon._maybe_push_instance(force=True))

        assert _refs(bare) == set()

    def test_pushes_on_force(self, instance: Path, bare: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        daemon = AgentDaemon(instance, DaemonConfig(instance_remote=str(bare)))

        asyncio.run(daemon._maybe_push_instance(force=True))

        assert {"main", "memory", "state"} <= _refs(bare)

    def test_a_directory_in_the_way_is_explained_not_raised(
        self, instance: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Catches: the daemon dying on `attach`'s refusal with a traceback."""
        import shutil

        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        daemon = AgentDaemon(instance, DaemonConfig())
        _git(instance.parent, "worktree", "remove", "--force", str(instance / "memory"))
        shutil.rmtree(instance / "memory", ignore_errors=True)
        (instance / "memory").mkdir()
        (instance / "memory" / "MEMORY.md").write_text("# copied by hand\n")

        asyncio.run(asyncio.wait_for(daemon.run(), timeout=30))

        assert "refusing to move or overwrite" in capsys.readouterr().out
        assert (instance / "memory" / "MEMORY.md").read_text() == "# copied by hand\n"


class TestTwoHosts:
    """The checks that stand in for a lease: a stale copy may not start, and a
    host that loses a push stops taking work."""

    def _diverge(self, instance: Path, bare: Path, tmp_path: Path) -> None:
        """Push, then let a second host push memory this one never sees."""
        home = instance.parent
        assert instance_remote.push(home, str(bare)).success
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", "-b", "memory", str(bare), str(other)], check=True)
        _git(
            other,
            "-c",
            "user.email=o@x",
            "-c",
            "user.name=o",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "learned elsewhere",
        )
        _git(other, "push", "-q", "origin", "memory")

    def test_nothing_pushed_yet_is_not_moved_on(self, instance: Path, bare: Path) -> None:
        assert instance_remote.moved_on(instance.parent, str(bare)).value == []

    def test_this_host_ahead_is_not_moved_on(self, instance: Path, bare: Path) -> None:
        home = instance.parent
        instance_remote.push(home, str(bare))
        (instance / "memory" / "MEMORY.md").write_text("# Memory\n- here\n")
        memory._commit(instance, "learn: here")
        assert instance_remote.moved_on(home, str(bare)).value == []

    def test_a_stale_copy_may_not_start(self, instance: Path, bare: Path, tmp_path: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        self._diverge(instance, bare, tmp_path)
        daemon = AgentDaemon(instance, DaemonConfig(instance_remote=str(bare)))

        assert "moved on elsewhere" in daemon._refuses_stale_start()
        forced = AgentDaemon(
            instance, DaemonConfig(instance_remote=str(bare), start_behind_remote=True)
        )
        assert forced._refuses_stale_start() == ""

    def test_a_lost_push_stops_new_work(self, instance: Path, bare: Path, tmp_path: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        self._diverge(instance, bare, tmp_path)
        (instance / "memory" / "MEMORY.md").write_text("# Memory\n- here\n")
        memory._commit(instance, "learn: here")
        daemon = AgentDaemon(instance, DaemonConfig(instance_remote=str(bare)))

        asyncio.run(daemon._maybe_push_instance(force=True))

        assert daemon._superseded
        assert _git(bare, "log", "-1", "--format=%s", "memory") == "learned elsewhere"
