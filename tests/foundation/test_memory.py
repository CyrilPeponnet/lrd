"""Memory v2: an index, one-line entries with sources, links between files."""

import subprocess
import sys
from pathlib import Path

import pytest

from lrd.capabilities import memory
from lrd.capabilities.memory import (
    INDEX,
    INDEX_BUDGET,
    Entry,
    add_entry,
    adopt_file,
    entries,
    migrate_legacy,
    problems,
    read_index,
    reads_in,
    remove_entry,
    retrieve,
    search,
)
from lrd.core import git


@pytest.fixture
def data(lrd_workspace: Path) -> Path:
    return lrd_workspace / "data"


def _status(data: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=data / "memory", capture_output=True, text=True
    ).stdout.strip()


class TestEntry:
    def test_round_trip(self) -> None:
        line = "- Deploys need the VPN [source: task:a1; source: task:b2; added: 2026-10-06; pin: true]"
        entry = Entry.parse(line, "procedures/deploy.md", 3)
        assert entry is not None
        assert entry.text == "Deploys need the VPN"
        assert entry.sources == ["task:a1", "task:b2"]
        assert entry.meta == {"added": "2026-10-06", "pin": "true"}
        assert entry.pinned and entry.line == 3
        assert entry.render() == line

    def test_several_metadata_groups_merge(self) -> None:
        entry = Entry.parse("- Use bun [source: operator] [added: 2026-10-01]")
        assert entry is not None
        assert entry.text == "Use bun"
        assert entry.sources == ["operator"] and entry.meta["added"] == "2026-10-01"

    def test_brackets_in_the_lesson_survive(self) -> None:
        entry = Entry.parse("- Call get_busy([a, b]) once per date [source: task:x]")
        assert entry is not None
        assert entry.text == "Call get_busy([a, b]) once per date"

    def test_not_a_bullet(self) -> None:
        assert Entry.parse("# Heading") is None
        assert Entry.parse("plain prose") is None
        assert Entry.parse("- ") is None

    def test_a_described_link_is_navigation_too(self, data: Path) -> None:
        """A dream wrote `- [[file]] — what is in it` and was refused for it."""
        base = memory.ensure_repo(data)
        (base / "procedures").mkdir()
        (base / "procedures" / "git.md").write_text("# git\n\n- Rebase first [source: task:a]\n")
        (base / INDEX).write_text(
            "# Memory\n\n## Index\n- [[procedures/git]] — branching, rebases\n"
        )
        assert [e.file for e in entries(data)] == ["procedures/git.md"]
        assert problems(data) == []

    def test_link_lines_are_not_entries(self, data: Path) -> None:
        add_entry(data, "Always rebase before pushing", file="procedures/git")
        # MEMORY.md now holds `- [[procedures/git]]`, which is navigation
        assert [e.file for e in entries(data)] == ["procedures/git.md"]


class TestAdd:
    def test_writes_links_and_commits(self, data: Path) -> None:
        added = add_entry(
            data, "Always rebase before pushing", file="procedures/git", source="task:t1"
        )
        assert added.success and added.value is not None
        text = (data / "memory" / "procedures" / "git.md").read_text()
        assert "- Always rebase before pushing [source: task:t1; added: " in text
        assert "[[procedures/git]]" in read_index(data)
        assert _status(data) == ""
        assert git.log(n=1, cwd=data / "memory")[0]["msg"].startswith("learn:")
        assert problems(data) == []

    def test_relearned_fact_strengthens_the_entry(self, data: Path) -> None:
        add_entry(
            data, "Batch get_busy calls per date", file="procedures/scheduling", source="task:a"
        )
        again = add_entry(
            data, "batch the get_busy calls per date", file="procedures/scheduling", source="task:b"
        )
        assert again.success and again.value is not None
        held = [e for e in entries(data) if e.file == "procedures/scheduling.md"]
        assert len(held) == 1
        assert held[0].sources == ["task:a", "task:b"] and held[0].meta["seen"] == "2"

    def test_force_writes_a_lookalike(self, data: Path) -> None:
        add_entry(data, "Batch get_busy calls per date", file="procedures/scheduling")
        add_entry(data, "Batch get_busy calls per date", file="procedures/scheduling", force=True)
        assert len(entries(data)) == 2

    def test_pin(self, data: Path) -> None:
        added = add_entry(data, "Never deploy on Friday", file="procedures/deploy", pin=True)
        assert added.value is not None and added.value.pinned

    def test_area_is_checked(self, data: Path) -> None:
        refused = add_entry(data, "Something", file="notes/random")
        assert not refused.success and "procedures" in (refused.error or "")

    def test_index_budget_is_enforced(self, data: Path) -> None:
        for i in range(40):
            add_entry(data, f"rule {i} " + "word " * 10 + f"unique{i}", force=True)
        assert len(read_index(data)) <= INDEX_BUDGET
        assert _status(data) == ""  # a refused write leaves nothing behind

    def test_remove(self, data: Path) -> None:
        add_entry(data, "Staging is read-only on Fridays", file="world/staging")
        removed = remove_entry(data, "world/staging", "read-only on fridays", reason="changed")
        assert removed.success
        assert entries(data) == []
        assert git.log(n=1, cwd=data / "memory")[0]["msg"].startswith("forget:")
        assert not remove_entry(data, "world/staging", "nothing", reason="x").success


class TestShape:
    def test_broken_link_unlinked_file_and_no_source(self, data: Path) -> None:
        base = memory.ensure_repo(data)
        (base / INDEX).write_text("# Memory\n\n## Index\n- [[procedures/missing]]\n")
        (base / "world").mkdir()
        (base / "world" / "orphan.md").write_text("# orphan\n\n- A fact with no source\n")
        found = "\n".join(problems(data))
        assert "[[procedures/missing]], which does not exist" in found
        assert "world/orphan.md is not linked from MEMORY.md" in found
        assert "has no source" in found

    def test_index_over_budget(self, data: Path) -> None:
        base = memory.ensure_repo(data)
        (base / INDEX).write_text("x" * (INDEX_BUDGET + 1))
        assert any("budget" in p for p in problems(data))


class TestReading:
    def test_search_and_retrieve(self, data: Path) -> None:
        add_entry(data, "Pin the redis client to 5.x", file="procedures/redis")
        add_entry(data, "Rebase before pushing", file="procedures/git")
        found = search(data, "redis client version")
        assert found and found[0][0].file == "procedures/redis.md"
        got = retrieve(data, "upgrade the redis client")
        assert [e.file for e in got] == ["procedures/redis.md"]

    def test_retrieve_skips_the_index_and_holds_its_budget(self, data: Path) -> None:
        add_entry(data, "redis lesson in the index")
        for i in range(30):
            add_entry(data, f"redis lesson number {i} zz{i}", file="procedures/redis", force=True)
        got = retrieve(data, "redis lesson", budget=300)
        assert got and all(e.file != INDEX for e in got)
        assert sum(len(e.text) + len(e.file) + 8 for e in got) <= 300

    def test_reads_in_transcript_calls(self) -> None:
        seen = reads_in(
            [
                "cat /x/data/memory/procedures/git.md",
                "lrd memory show world/staging",
                'lrd memory search "redis timeout"',
                "grep -r foo memory/MEMORY.md",
                "ls src/",
            ]
        )
        assert seen["read"] == ["MEMORY.md", "procedures/git.md", "world/staging.md"]
        assert seen["searched"] == ["redis timeout"]


class TestFleet:
    def test_adopt_resources_every_entry(self, data: Path) -> None:
        content = "# failover\n\n- Fail over to b when a is 5xx [source: task:z]\n"
        adopted = adopt_file(data, "peer-1", "failover.md", content)
        assert adopted.value == "procedures/from-peer-1/failover.md"
        (entry,) = entries(data)
        assert entry.sources == ["peer:peer-1", "task:z"]
        assert problems(data) == []
        assert not adopt_file(data, "peer-1", "failover.md", content).success

    def test_shared_files_are_procedures_only(self, data: Path) -> None:
        add_entry(data, "How we deploy", file="procedures/deploy")
        add_entry(data, "Our staging host", file="world/staging")
        assert list(memory.shared_files(data)) == ["procedures/deploy.md"]


class TestMigrate:
    def test_node_format_becomes_files(self, data: Path) -> None:
        base = data / "memory"
        (base / "patterns").mkdir()
        (base / "entities").mkdir()
        (base / "events").mkdir()
        (base / "patterns" / "batch-busy.md").write_text(
            "---\ntitle: Batch busy\ndescription: Call get_busy once per date\nhot: true\n---\nBody.\n"
        )
        (base / "entities" / "calendar-api.md").write_text(
            "---\ntitle: Calendar API\ndescription: Rate limited at 10 rps\norigin: b-01\n---\nMore.\n"
        )
        (base / "events" / "run-1.md").write_text("---\ntitle: run\n---\nhappened\n")
        git.commit("seed", cwd=base)

        migrated = migrate_legacy(data)
        assert migrated.value == {"procedures": 1, "world": 1, "events_dropped": 1, "hot": 1}
        assert not (base / "events").exists() and not (base / "patterns").exists()
        texts = {e.file: e for e in entries(data) if e.file != INDEX}
        assert texts["procedures/batch-busy.md"].text == "Call get_busy once per date"
        assert texts["world/calendar-api.md"].sources == ["peer:b-01"]
        assert "Call get_busy once per date" in read_index(data)
        assert problems(data) == []
        assert _status(data) == ""
        assert not migrate_legacy(data).success


FACTS = [
    "Redis pins to five",
    "Kafka partitions twelve",
    "Postgres vacuum nightly",
    "Nginx reloads gracefully",
    "Terraform locks state",
    "Grafana dashboards versioned",
]


class TestWriterLock:
    """Memory commits serialize across processes, not just threads."""

    def test_concurrent_processes_all_commit(self, data: Path) -> None:
        add_entry(data, "seed lesson", file="world/seed")
        script = (
            "import sys;"
            "from lrd.capabilities.memory import add_entry;"
            "add_entry(sys.argv[1], sys.argv[3], file='world/' + sys.argv[2])"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", script, str(data), f"topic{i}", fact])
            for i, fact in enumerate(FACTS)
        ]
        assert [p.wait() for p in procs] == [0] * 6
        assert all((data / "memory" / "world" / f"topic{i}.md").exists() for i in range(6))
        assert all(f"[[world/topic{i}]]" in read_index(data) for i in range(6))
        assert _status(data) == ""

    def test_lock_is_reentrant(self, data: Path) -> None:
        from lrd.capabilities.memory import memory_writer

        with memory_writer(data), memory_writer(data):
            add_entry(data, "nested lesson", file="world/nested")
        assert (data / "memory" / "world" / "nested.md").exists()
