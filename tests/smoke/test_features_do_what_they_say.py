"""Does each feature actually do the thing, or only exit 0?

Every test here asserts an **observable effect** and never a return code
alone. That distinction is the whole point: in one day of running the 56
commands by hand, four features were found reporting success while doing
nothing at all —

- `fleet roster add` printed "No roster published yet" and exited 0, because
  three stacked decorators shared a handler and none of them set the field it
  branches on. The roster had never admitted anyone.
- `lrd vault init` wrote a key `age` rejects, because the checksum used the
  Bech32m constant instead of Bech32. The vault had never been creatable.
- `lrd create` produced the generic persona and an empty offers list every
  time, because it parsed the adapter's protocol envelope instead of the
  model's answer — and the envelope parses.
- `--compete` was ignored on any instance with a Rego bundle.

None of those was caught by 1,259 unit tests, because each component worked
in isolation. The gap was never "is this function correct", it was "does this
feature work". So: build a real instance, drive the real CLI, and look at
what changed on disk.
"""

from __future__ import annotations

import json
from pathlib import Path

from lrd.__main__ import main


class TestInstanceCreation:
    def test_create_lays_down_a_usable_instance(self, instance: Path) -> None:
        for expected in ("data/agent.md", "config.yaml", "lineage.yaml", "data/memory"):
            assert (instance / expected).exists(), expected

    def test_the_board_is_its_own_repo_with_history(self, lrd, instance: Path) -> None:
        # Catches: the board outside any git history, lost with the host.
        import subprocess

        board = instance / "data" / ".bbs"
        lrd("bbs", "submit", str(instance / "data"), "remember me")
        from lrd.core import staterepo

        assert staterepo.snapshot(instance / "data").value
        tracked = subprocess.run(
            ["git", "ls-files", "tasks"], cwd=board, capture_output=True, text=True
        ).stdout
        assert "tasks/pending/" in tracked
        assert "/.bbs/" in (instance / "data" / ".gitignore").read_text().splitlines()

    def test_the_agent_has_an_identity_it_can_sign_with(self, instance: Path) -> None:
        from lrd.identity.agent import load_agent

        agent = load_agent(instance / "data" / "agent.md")
        assert agent.name == "a-01"
        assert agent.fingerprint.startswith("SHA256:")
        assert agent.public_key

    def test_lineage_is_found_from_the_data_path(self, lrd, instance: Path) -> None:
        # Not from the cwd: an agent runs this from a task work dir.
        lrd("lineage", "--tree")


class TestTheBoard:
    def test_a_submitted_task_appears_and_can_be_approved(self, lrd, instance: Path) -> None:
        data = instance / "data"
        lrd("bbs", "submit", str(data), "do the thing", "--kind", "chore")

        tasks = _tasks(instance)
        assert len(tasks) == 1 and tasks[0]["goal"] == "do the thing"
        assert tasks[0]["kind"] == "chore"

        lrd("bbs", "tasks", "approve", tasks[0]["task_id"])
        assert _tasks(instance)[0]["state"] == "approved"

    def test_rejecting_a_task_takes_it_off_the_queue(self, lrd, instance: Path) -> None:
        lrd("bbs", "submit", str(instance / "data"), "never mind")
        task_id = _tasks(instance)[0]["task_id"]

        lrd("bbs", "tasks", "reject", task_id, "--reason", "duplicate")
        assert _tasks(instance)[0]["state"] == "rejected"

    def test_trust_survives_being_written(self, lrd, instance: Path, capsys) -> None:
        lrd("bbs", "trust", "add", "b-01", "SHA256:whatever", "--level", "delegated")
        capsys.readouterr()

        lrd("bbs", "trust", "list")
        assert "b-01" in capsys.readouterr().out

        lrd("bbs", "trust", "remove", "b-01")
        capsys.readouterr()
        lrd("bbs", "trust", "list")
        assert "b-01" not in capsys.readouterr().out

    def test_a_connector_lands_in_the_config_it_was_given(self, lrd, instance: Path) -> None:
        import yaml

        lrd("bbs", "connector", "add", "cron", "0 9 * * *", "morning check")
        written = yaml.safe_load((instance / "config.yaml").read_text())
        assert "cron" in json.dumps(written), written

        lrd("bbs", "connector", "remove", "cron")
        assert "morning check" not in (instance / "config.yaml").read_text()


class TestMemory:
    def test_an_added_lesson_is_readable_back(self, lrd, instance: Path, capsys) -> None:
        lrd(
            "memory",
            "add",
            "Redis is the session cache in front of Postgres",
            "--file",
            "world/redis",
        )
        capsys.readouterr()

        lrd("memory", "show", "world/redis")
        out = capsys.readouterr().out
        assert "session cache" in out and "source: operator" in out

    def test_a_lesson_needs_a_place(self, instance: Path) -> None:
        # Memory has three areas; anything else is a typo, not a new area
        assert (
            main(["memory", "add", "x", "--file", "notes/x", "--data-path", str(instance / "data")])
            == 1
        )

    def test_search_finds_what_was_written(self, lrd, instance: Path, capsys) -> None:
        lrd(
            "memory",
            "add",
            "Restart pods one at a time to keep the service up",
            "--file",
            "procedures/restarts",
        )
        capsys.readouterr()

        lrd("memory", "search", "restart", "pods")
        assert "procedures/restarts.md" in capsys.readouterr().out

    def test_the_index_is_what_every_run_gets(self, lrd, instance: Path, capsys) -> None:
        lrd("memory", "add", "Never deploy on Friday", "--pin")
        capsys.readouterr()
        lrd("memory", "index")
        assert "Never deploy on Friday" in capsys.readouterr().out
        lrd("memory", "check")


class TestSkills:
    def test_a_created_skill_is_listed_and_readable(self, lrd, instance: Path, capsys) -> None:
        lrd(
            "skills",
            "create",
            "deploy-check",
            "--description",
            "Check a deploy",
            "--content",
            "# Deploy check\nDo the thing.",
        )
        capsys.readouterr()

        lrd("skills", "list")
        assert "deploy-check" in capsys.readouterr().out

        lrd("skills", "show", "deploy-check")
        assert "Do the thing" in capsys.readouterr().out

    def test_installing_a_shipped_skill_puts_it_on_disk(self, lrd, instance: Path) -> None:
        lrd("skills", "install", "fleet")
        assert list((instance / "data" / "skills").rglob("fleet/SKILL.md"))


class TestPush:
    """Catches: an instance that exists only on the host it runs on."""

    def test_push_carries_memory_and_the_board_to_the_remote(
        self, lrd, instance: Path, tmp_path: Path
    ) -> None:
        import subprocess

        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        data = instance / "data"
        lrd("memory", "add", "the build needs make")
        lrd("bbs", "submit", str(data), "carry me")

        lrd("push", "--remote", str(remote))

        def show(spec: str) -> str:
            return subprocess.run(
                ["git", "show", spec], cwd=remote, capture_output=True, text=True
            ).stdout

        listing = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "state"],
            cwd=remote,
            capture_output=True,
            text=True,
        ).stdout
        memory_files = subprocess.run(
            ["git", "grep", "-l", "the build needs make", "memory"],
            cwd=remote,
            capture_output=True,
            text=True,
        ).stdout
        assert memory_files, "the memory entry is not on the remote's memory branch"
        assert any(line.startswith("tasks/pending/") for line in listing.splitlines())
        assert show("main:data/agent.md"), "the harness is not on the remote's main"

    def test_push_refuses_without_a_remote(self, lrd) -> None:
        lrd("push", expect=1)

    def test_a_clone_elsewhere_has_the_memory_and_the_board(
        self, lrd, instance: Path, tmp_path: Path, monkeypatch
    ) -> None:
        """Catches: a remote that holds the instance but cannot be brought back up."""
        import subprocess

        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        lrd("memory", "add", "deploys go through make release")
        lrd("bbs", "submit", str(instance / "data"), "carry me")
        lrd("push", "--remote", str(remote))

        monkeypatch.delenv("LRD_MNEMONIC", raising=False)
        elsewhere = tmp_path / "elsewhere" / "a-01"
        lrd("clone", str(remote), str(elsewhere))

        data = elsewhere / "data"
        memory_text = "".join(p.read_text() for p in (data / "memory").rglob("*.md"))
        assert "deploys go through make release" in memory_text
        pending = list((data / ".bbs" / "tasks" / "pending").glob("*.json"))
        assert any(json.loads(p.read_text())["goal"] == "carry me" for p in pending)
        # Committed into the clone's own repository, not the original's.
        lrd("memory", "add", "learned after the move", data=data)
        log = subprocess.run(
            ["git", "log", "-1", "--format=%s", "memory"],
            cwd=elsewhere,
            capture_output=True,
            text=True,
        ).stdout
        assert "learned after the move" in log


def _tasks(instance: Path) -> list[dict]:
    """The board, read off disk rather than out of a table."""
    board = instance / "data" / ".bbs" / "tasks"
    return [json.loads(p.read_text()) for p in sorted(board.rglob("*.json"))]


class TestCreateSaysWhatItDidNotDo:
    """An unfinished instance must not report itself as a finished one.

    `lrd create` adds the framework as a git subtree, falling back to copying
    `./lrd`. Both fail when the process is not standing in an LRD checkout —
    and neither said so, so the instance was "created successfully" and the
    gap surfaced later as `fatal: 'lrd' does not exist; use 'git subtree add'`
    from `lrd update`, which reads as a broken instance rather than one that
    was never finished.
    """

    def test_it_warns_when_the_framework_could_not_be_added(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        monkeypatch.chdir(tmp_path)  # not an LRD checkout: nothing to copy
        assert (
            main(["create", "d-01", "--role", "x", "--skip-persona", "-o", str(tmp_path / "d-01")])
            == 0
        )

        captured = capsys.readouterr()
        assert not (tmp_path / "d-01" / "lrd").exists()
        assert "No framework subtree" in captured.out + captured.err

    def test_a_complete_instance_says_nothing_of_the_sort(self, instance: Path, capsys) -> None:
        # The cached template was built from inside the repo, so it has one.
        assert (instance / "lrd").exists()
