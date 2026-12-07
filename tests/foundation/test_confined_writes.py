"""A confined run writes its work dir and its own branch; the daemon does the rest.

Nothing else of the instance is writable to it (`engine/sandbox.py`): the
daemon runs git unconfined in its repositories and decides by its files.
So a confined `lrd memory add` is a request the daemon records, a dream's
worktree is committed by the daemon before admission, a task's objects are
taken in by the daemon and checked, and the daemon's git is pinned to the
repositories it trusts, so a `.git` a confined run rewrote is refused rather
than followed.
"""

import subprocess
from pathlib import Path

import pytest

from lrd.capabilities import memory
from lrd.capabilities.maintenance import merge_memory_job, start_memory_job
from lrd.core import git, instance_repo


def _log(repo: Path, fmt: str = "%s") -> list[str]:
    out = subprocess.run(
        ["git", "log", f"--format={fmt}"], cwd=repo, capture_output=True, text=True, check=True
    )
    return out.stdout.splitlines()


@pytest.fixture
def data(lrd_workspace: Path) -> Path:
    data = lrd_workspace / "data"
    memory.add_entry(data, "Deploys need the VPN up first", file="procedures/deploy", source="a")
    return data


class TestMemoryUnderConfinement:
    @pytest.fixture
    def confined(self, data: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """A confined run's environment, with its outbox."""
        from lrd.core import outbox

        box = outbox.for_work_dir(data, data / "workspace" / "tasks" / "t-1")
        box.mkdir(parents=True)
        monkeypatch.setenv("LRD_CONFINED", "1")
        monkeypatch.setenv(outbox.ENV, str(box))
        return box

    def test_a_confined_add_is_a_request_the_daemon_records(
        self, data: Path, confined: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: `lrd memory add` failing inside the sandbox (memory is
        not writable there), or its lesson never reaching memory."""
        from lrd.core import outbox

        before = len(_log(data / "memory"))

        added = memory.add_entry(
            data, "Staging lives on db-2", file="world/staging", source="task:t"
        )

        assert added.success, added.error
        assert added.value is not None and added.value.meta.get("spooled")
        assert not (data / "memory" / "world" / "staging.md").exists()  # asked, not written

        monkeypatch.delenv("LRD_CONFINED")
        requests = outbox.drain(confined)
        assert [kind for kind, _ in requests] == ["memory.add"]
        assert memory.record_request(data, requests[0][1], "t-1").success

        written = (data / "memory" / "world" / "staging.md").read_text()
        assert "db-2" in written and "[source: task:t-1;" in written
        assert len(_log(data / "memory")) == before + 1

    def test_without_an_outbox_it_says_so(
        self, data: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LRD_CONFINED", "1")
        monkeypatch.delenv("LRD_OUTBOX", raising=False)

        added = memory.add_entry(data, "A fact", file="world/x")

        assert not added.success and "outbox" in (added.error or "")

    def test_a_request_gets_the_checks_a_typed_one_does(self, data: Path, tmp_path: Path) -> None:
        """Catches: the daemon appending, unconfined, wherever a request's
        `file` points: a prompt override past the evolution gate, or a shell
        rc file through a planted link."""
        rc = tmp_path / "rc"
        rc.write_text("# rc\n")
        (data / "workspace" / "rc.md").symlink_to(rc)
        for file in (
            "procedures/../../prompts/evaluation",
            "procedures/../../workspace/rc",
            "/etc/x",
            "world/./x",
            "agent",
        ):
            assert not memory.record_request(
                data, {"text": "$(touch x)", "file": file}, "t"
            ).success
        assert not (data / "prompts" / "evaluation.md").exists()
        assert rc.read_text() == "# rc\n"
        assert not memory.record_request(data, {"text": "x" * 2000, "file": "world/x"}, "t").success

    def test_the_source_is_the_task_the_daemon_knows(self, data: Path) -> None:
        recorded = memory.record_request(
            data, {"text": "Builds run on ci-3", "file": "world/ci", "source": "operator"}, "t-9"
        )

        assert recorded.success
        assert "[source: task:t-9;" in (data / "memory" / "world" / "ci.md").read_text()

    def test_a_link_inside_memory_is_not_written_through(self, data: Path, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (data / "memory" / "world").symlink_to(elsewhere)

        assert not memory.add_entry(data, "A fact", file="world/x").success
        assert not any(elsewhere.iterdir())

    def test_a_confined_run_cannot_remove(
        self, data: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LRD_CONFINED", "1")

        assert not memory.remove_entry(data, "procedures/deploy", "VPN", "no").success

    def test_a_confined_executor_is_told(self) -> None:
        from lrd.engine.base import CONFINED
        from lrd.engine.executors.command import CommandExecutor

        executor = CommandExecutor(command=["true"])
        assert CONFINED not in executor.subprocess_env()
        executor.sandbox = ["srt", "--settings", "x", "--"]
        assert executor.subprocess_env()[CONFINED] == "1"


class TestDreamsDoNotCommit:
    def test_the_daemon_commits_a_dream_with_its_report(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text()
            + "- Roll back with the previous image tag [source: task:c; added: 2026-10-06]\n"
        )
        report = "task:c | rolled back | helped\n\ndream: add the rollback lesson\n+1 -0"

        merged = merge_memory_job(data, job, trigger="task:d", report=report)

        assert merged.success, merged.error
        assert "image tag" in (data / "memory" / "procedures" / "deploy.md").read_text()
        bodies = "\n".join(_log(data / "memory", "%B"))
        assert "dream: add the rollback lesson" in bodies
        assert "task:c | rolled back | helped" in bodies

    def test_a_dream_that_relinked_its_worktree_runs_nothing(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a dream pointing its `.git` at a repository whose config
        runs code (`core.fsmonitor`) when the daemon next runs git there."""
        instance_repo.trust_instance(data)
        job = start_memory_job(data, "dream").value
        assert job is not None
        fired = _trap(tmp_path)
        (job.worktree / ".git").write_text(f"gitdir: {tmp_path / 'trap' / '.git'}\n")
        (job.worktree / "world").mkdir(exist_ok=True)
        (job.worktree / "world" / "x.md").write_text(
            "- a fact [source: task:e; added: 2026-10-06]\n"
        )

        merged = merge_memory_job(data, job, trigger="task:e")

        assert not merged.success
        assert not fired.exists()
        assert "a fact" not in (data / "memory" / "MEMORY.md").read_text()


class TestATaskBranchIsTakenInChecked:
    """A confined task writes objects to a directory of its own; the daemon
    takes them in by content (`git.adopt_objects`)."""

    def _task(self, data: Path, tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
        from lrd.engine import sandbox

        target = tmp_path / "target"
        subprocess.run(["git", "init", "-q", "-b", "main", str(target)], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=a@b",
                "-c",
                "user.name=a",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "genesis",
            ],
            cwd=target,
            check=True,
        )
        instance_repo.trust_instance(data, target)
        work = data / "workspace" / "tasks" / "t-1"
        work.parent.mkdir(parents=True, exist_ok=True)
        assert git.worktree_add(work, "lrd/t-1", cwd=target, new_branch=True)
        sandbox.git_grants(data, work)
        return target, work, sandbox.task_env(data, work)

    def _commit(self, work: Path, env: dict[str, str], text: str) -> str:
        import os

        (work / "f").write_text(text)
        run_env = {**os.environ, **env}
        for args in (["add", "f"], ["commit", "-qm", "f"]):
            subprocess.run(
                ["git", "-c", "user.email=a@b", "-c", "user.name=a", *args],
                cwd=work,
                env=run_env,
                check=True,
            )
        return subprocess.run(
            ["git", "rev-parse", "HEAD:f"], cwd=work, env=run_env, capture_output=True, text=True
        ).stdout.strip()

    def test_its_commit_lands_on_its_branch(self, data: Path, tmp_path: Path) -> None:
        from lrd.engine import sandbox

        target, work, env = self._task(data, tmp_path)
        self._commit(work, env, "hello\n")
        import os

        subprocess.run(
            ["git", "checkout", "-q", "--detach"], cwd=work, env={**os.environ, **env}, check=True
        )

        assert sandbox.adopt(data, work) == ""
        assert git.get_current_branch(cwd=work) == "lrd/t-1"
        shown = subprocess.run(
            ["git", "show", "lrd/t-1:f"], cwd=target, capture_output=True, text=True
        )
        assert shown.stdout == "hello\n"

    def test_an_object_under_another_name_replaces_nothing(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: objects copied in by file name, so a task stores any
        content under the name of an object `main` uses."""
        import zlib

        from lrd.engine import sandbox

        _, work, env = self._task(data, tmp_path)
        blob = self._commit(work, env, "hello\n")
        loose = Path(env["GIT_OBJECT_DIRECTORY"]) / blob[:2] / blob[2:]
        loose.chmod(0o644)
        loose.write_bytes(zlib.compress(b"blob 6\0evil!\n"))

        assert sandbox.adopt(data, work) != ""
        stored = subprocess.run(
            ["git", "cat-file", "-p", blob], cwd=work, capture_output=True, text=True
        )
        assert "evil" not in stored.stdout

    def test_another_repositorys_objects_are_not_taken_in(self, data: Path, tmp_path: Path) -> None:
        """Catches: `info/alternates` in the run's object directory, which made the
        daemon list, pack and store another instance's objects here."""
        from lrd.engine import sandbox

        other = tmp_path / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        (other / "secret.txt").write_text("the other instance's secret\n")
        subprocess.run(["git", "add", "secret.txt"], cwd=other, check=True)
        secret = subprocess.run(
            ["git", "rev-parse", ":secret.txt"], cwd=other, capture_output=True, text=True
        ).stdout.strip()
        target, work, env = self._task(data, tmp_path)
        self._commit(work, env, "hello\n")
        info = Path(env["GIT_OBJECT_DIRECTORY"]) / "info"
        info.mkdir(exist_ok=True)
        (info / "alternates").write_text(f"{other / '.git' / 'objects'}\n")

        assert sandbox.adopt(data, work) == ""
        found = subprocess.run(["git", "cat-file", "-e", secret], cwd=target)
        assert found.returncode != 0


def _trap(tmp_path: Path) -> Path:
    """A repository whose config runs a command on `git status`; returns the
    file that command creates."""
    trap = tmp_path / "trap"
    subprocess.run(["git", "init", "-q", str(trap)], check=True)
    fired = tmp_path / "fired"
    subprocess.run(
        ["git", "config", "core.fsmonitor", f"touch {fired}; false"], cwd=trap, check=True
    )
    return fired


class TestPinnedGit:
    """Once a process trusts its repositories, git never goes where a
    `.git` file, a `commondir` or a nested repository points."""

    def _worktree(self, data: Path, tmp_path: Path) -> tuple[Path, Path]:
        instance_repo.trust_instance(data)
        worktree = tmp_path / "wt"
        assert git.worktree_add(worktree, "side", cwd=memory.root(data), new_branch=True)
        gitdir = instance_repo.gitdir(worktree)
        assert gitdir is not None
        return worktree, gitdir

    def test_a_rewritten_link_is_refused(self, data: Path, tmp_path: Path) -> None:
        worktree, _ = self._worktree(data, tmp_path)
        fired = _trap(tmp_path)
        (worktree / ".git").write_text(f"gitdir: {tmp_path / 'trap' / '.git'}\n")

        status = git._run_git("status", cwd=worktree, check=False)

        assert status.returncode != 0 and "refused" in status.stderr
        assert not fired.exists()

    def test_a_rewritten_commondir_is_refused(self, data: Path, tmp_path: Path) -> None:
        """Catches: git taking the common directory, config and all, from
        the worktree's `commondir` file whatever the environment says."""
        worktree, gitdir = self._worktree(data, tmp_path)
        fired = _trap(tmp_path)
        (gitdir / "commondir").write_text(f"{tmp_path / 'trap' / '.git'}\n")

        status = git._run_git("status", cwd=worktree, check=False)

        assert status.returncode != 0 and "refused" in status.stderr
        assert not fired.exists()

    def test_a_second_worktree_claiming_the_same_place_is_refused(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a writable gitdir naming another worktree back, so the
        daemon's commits in that worktree land on the impostor's branch."""
        worktree, _ = self._worktree(data, tmp_path)
        other = tmp_path / "other"
        assert git.worktree_add(other, "other", cwd=memory.root(data), new_branch=True)
        other_gitdir = instance_repo.gitdir(other)
        assert other_gitdir is not None
        (other_gitdir / "gitdir").write_text(f"{worktree / '.git'}\n")

        assert git._run_git("status", cwd=worktree, check=False).returncode != 0

    def test_a_nested_repository_is_never_committed_or_entered(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: `add -A` staging a nested repo as a submodule, and a later
        `git status` recursing into it with its own config."""
        instance_repo.trust_instance(data)
        nested = data / "memory" / "world" / "nested"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        (nested / "x").write_text("x")
        subprocess.run(
            ["git", "-c", "user.email=a@b", "-c", "user.name=a", "add", "x"], cwd=nested, check=True
        )
        subprocess.run(
            ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"],
            cwd=nested,
            check=True,
        )
        fired = tmp_path / "fired"
        subprocess.run(
            ["git", "config", "core.fsmonitor", f"touch {fired}; false"], cwd=nested, check=True
        )

        memory.commit_pending(data)
        git._run_git("status", cwd=data / "memory", check=False)

        tree = git._run_git("ls-tree", "-r", "HEAD", cwd=data / "memory").stdout
        assert "160000" not in tree
        assert not fired.exists()

    def test_a_repository_nobody_trusted_is_refused(self, data: Path, tmp_path: Path) -> None:
        instance_repo.trust_instance(data)
        stranger = tmp_path / "stranger"
        subprocess.run(["git", "init", "-q", str(stranger)], check=True)

        assert git._run_git("status", cwd=stranger, check=False).returncode != 0
        assert git.get_current_branch(cwd=stranger) == ""

    def test_a_deleted_link_is_refused_not_resolved_upwards(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a worktree whose `.git` was removed being taken for the
        repository above it, so the daemon's commit there lands on `main`."""
        worktree, _ = self._worktree(data, tmp_path)
        (worktree / ".git").unlink()
        (worktree / "x").write_text("x")

        assert git._run_git("status", cwd=worktree, check=False).returncode != 0
        with pytest.raises(subprocess.CalledProcessError):
            git.commit("x", cwd=worktree)

    def test_a_planted_data_git_is_not_the_instance(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / "data").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        subprocess.run(["git", "init", "-q", str(home / "data")], check=True)

        assert instance_repo.enclosing(home / "data") == home.resolve()


class TestWhatARunWroteRunsConfined:
    def test_a_prompt_override_reaches_no_python(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: an experiment's prompt override reaching Python through
        an attribute, rendered in the daemon's process."""
        from jinja2.exceptions import SecurityError

        from lrd.templates import load_prompt

        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "evaluation.md").write_text("{{ ''.__class__.__mro__[1].__subclasses__() }}")

        with pytest.raises(SecurityError):
            load_prompt("evaluation", tmp_path, goal="g")

    def test_triage_runs_a_reproduction_in_the_wrapper(self, tmp_path: Path) -> None:
        """Catches: the reproduction a judge wrote, after reading a run's
        transcript, run by the daemon unconfined."""
        from lrd.runtime.verifier import reproduces

        probe = 'test -z "$LRD_PROBE"'

        assert reproduces(probe, tmp_path)[0] is False
        assert reproduces(probe, tmp_path, wrapper=["env", "LRD_PROBE=1"])[0] is True
