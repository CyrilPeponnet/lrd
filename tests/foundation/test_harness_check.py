"""A harness the executor would not load passes every later gate as "no effect".

Taken from Harness² (`core/tree.validate`): check a proposed harness before it
runs, list every problem in words the proposer can act on, and hand the list
back as the gate's feedback. Only problems the branch introduced count.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from lrd.capabilities.harness_check import (
    ALWAYS_ON_MAX,
    always_on_chars,
    introduced,
    leaked_values,
    problems,
)

SKILL = "---\nname: {name}\ndescription: {desc}\n---\n{body}\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def harness(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "skills" / "domain" / "hello").mkdir(parents=True)
    (data / "skills" / "domain" / "hello" / "SKILL.md").write_text(
        SKILL.format(name="hello", desc="says hello", body="Say hello.")
    )
    (data / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.\n")
    return data


def _skill(data: Path, name: str, text: str) -> Path:
    path = data / "skills" / "domain" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestWhatIsDroppedSilently:
    def test_a_clean_harness_has_nothing_to_say(self, harness: Path) -> None:
        assert problems(harness) == []

    def test_a_skill_without_a_description(self, harness: Path) -> None:
        _skill(harness, "mute", "---\nname: mute\n---\nBody.\n")
        (found,) = problems(harness)
        assert "skills/domain/mute/SKILL.md needs a `description:`" in found

    def test_a_name_that_differs_from_its_directory(self, harness: Path) -> None:
        _skill(harness, "booking", SKILL.format(name="book", desc="d", body="b"))
        (found,) = problems(harness)
        assert "`name: book`" in found and "`booking`" in found

    def test_top_level_keys_compliant_executors_reject(self, harness: Path) -> None:
        _skill(harness, "old", "---\nname: old\ndescription: d\ntriggers: [x]\n---\nb\n")
        (found,) = problems(harness)
        assert "triggers" in found and "metadata:" in found

    def test_frontmatter_that_does_not_parse(self, harness: Path) -> None:
        _skill(harness, "broken", "---\nname: broken\ndescription: [unclosed\n---\nb\n")
        (found,) = problems(harness)
        assert "not valid YAML" in found

    def test_a_script_the_skill_names_but_does_not_ship(self, harness: Path) -> None:
        path = _skill(
            harness, "calc", SKILL.format(name="calc", desc="d", body="Run `scripts/sum.py`.")
        )
        (found,) = problems(harness)
        assert "`scripts/sum.py`" in found
        (path.parent / "scripts").mkdir()
        (path.parent / "scripts" / "sum.py").write_text("print(1)\n")
        assert problems(harness) == []

    def test_a_target_repo_command_quoted_in_a_skill_is_not_a_reference(
        self, harness: Path
    ) -> None:
        """The shipped self-repair skill quotes `python3 tools/check_skill_flags.py`
        as an example verifier for the framework repo. Not the skill's to ship."""
        _skill(
            harness,
            "repair",
            SKILL.format(name="repair", desc="d", body='--verifier "python3 tools/check.py"'),
        )
        assert problems(harness) == []

    def test_code_that_does_not_compile(self, harness: Path) -> None:
        (harness / "tools").mkdir()
        (harness / "tools" / "slot.py").write_text("def f(:\n")
        (found,) = problems(harness)
        assert found.startswith("tools/slot.py does not compile")

    def test_a_persona_that_does_not_load(self, harness: Path) -> None:
        (harness / "agent.md").write_text("---\nname: [broken\n---\nx\n")
        (found,) = problems(harness)
        assert "agent.md does not load" in found and "live persona" in found

    def test_a_tool_the_persona_loads_from_the_harness_but_is_not_there(
        self, harness: Path
    ) -> None:
        (harness / "agent.md").write_text(
            "---\nname: test-agent\ntools:\n  pi: ['-e', '{harness}/tools/slot.ts']\n---\nx\n"
        )
        (found,) = problems(harness)
        assert "`{harness}/tools/slot.ts`" in found


class TestOnlyWhatTheBranchIntroduced:
    def test_a_problem_already_on_the_base_is_not_the_proposal_s(
        self, harness: Path, tmp_path: Path
    ) -> None:
        _skill(harness, "mute", "---\nname: mute\n---\nBody.\n")
        branch = tmp_path / "branch"
        subprocess.run(["cp", "-R", str(harness), str(branch)], check=True)
        assert introduced(branch, harness) == []
        _skill(branch, "mute2", "---\nname: mute2\n---\nBody.\n")
        (found,) = introduced(branch, harness)
        assert "mute2" in found


class TestAlwaysOnText:
    def test_it_counts_the_persona_and_the_skills_index(self, harness: Path) -> None:
        before = always_on_chars(harness)
        _skill(harness, "more", SKILL.format(name="more", desc="x" * 100, body="b"))
        assert always_on_chars(harness) - before == len("- more: " + "x" * 100 + "\n")

    def test_growing_past_the_cap_is_refused(self, harness: Path, tmp_path: Path) -> None:
        """The persona body is already cut at 500 characters; what grows without
        limit is the skills index, one description per skill, every run."""
        branch = tmp_path / "branch"
        subprocess.run(["cp", "-R", str(harness), str(branch)], check=True)
        for i in range(25):
            _skill(branch, f"s{i}", SKILL.format(name=f"s{i}", desc="x" * 180, body="b"))
        (found,) = introduced(branch, harness)
        assert f"over the {ALWAYS_ON_MAX:,} cap" in found and "cut some" in found

    def test_shrinking_while_still_over_is_allowed(self, harness: Path, tmp_path: Path) -> None:
        for i in range(25):
            _skill(harness, f"s{i}", SKILL.format(name=f"s{i}", desc="x" * 180, body="b"))
        branch = tmp_path / "branch"
        subprocess.run(["cp", "-R", str(harness), str(branch)], check=True)
        subprocess.run(["rm", "-r", str(branch / "skills" / "domain" / "s0")], check=True)
        assert always_on_chars(branch) > ALWAYS_ON_MAX
        assert introduced(branch, harness) == []


class TestAGateSAnswerIsNotALesson:
    def test_a_verifier_literal_in_a_skill_is_flagged(self, harness: Path) -> None:
        _skill(harness, "q", SKILL.format(name="q", desc="d", body="The total is 4187."))
        (found,) = leaked_values(harness, ["4187"])
        assert "skills/domain/q/SKILL.md contains '4187'" in found

    def test_one_the_base_already_had_is_not_the_branch_s(
        self, harness: Path, tmp_path: Path
    ) -> None:
        _skill(harness, "q", SKILL.format(name="q", desc="d", body="Port 8080."))
        branch = tmp_path / "branch"
        subprocess.run(["cp", "-R", str(harness), str(branch)], check=True)
        assert introduced(branch, harness, ["8080"]) == []


class TestTheCommand:
    """`lrd evolution check <name>` is the proposal's verifier: plain lines on
    stdout, exit 1 on any problem, and uncommitted work counts as one."""

    @pytest.fixture
    def instance(self, tmp_path: Path, harness: Path) -> Path:
        root = harness.parent
        (harness / ".gitignore").write_text("/memory/\n/workspace/\n/.bbs/\n")
        _git(root, "init", "-b", "main")
        _git(root, "config", "user.email", "t@lrd")
        _git(root, "config", "user.name", "T")
        _git(root, "add", "-A")
        _git(root, "commit", "-m", "genesis")
        return harness

    def _check(self, data: Path, *args: str) -> subprocess.CompletedProcess:
        import sys

        return subprocess.run(
            [sys.executable, "-m", "lrd", "evolution", "check", *args, "--data-path", str(data)],
            capture_output=True,
            text=True,
        )

    def test_a_clean_branch_passes_and_a_broken_one_lists_why(self, instance: Path) -> None:
        from lrd.capabilities.evolution import propose_experiment

        exp = propose_experiment(instance, "auto-1").value
        assert exp is not None
        assert self._check(instance, "auto-1").returncode == 0

        branch = Path(exp.worktree) / exp.data_rel
        _skill(branch, "mute", "---\nname: mute\n---\nBody.\n")
        out = self._check(instance, "auto-1")
        assert out.returncode == 1
        assert "needs a `description:`" in out.stdout and "uncommitted" in out.stdout

    def test_it_reads_the_board_for_what_gates_check(self, instance: Path) -> None:
        tasks = instance / ".bbs" / "tasks" / "completed"
        tasks.mkdir(parents=True)
        (tasks / "task-1.json").write_text(json.dumps({"verifier": 'grep -q "4187" r.md'}))
        _skill(instance, "q", SKILL.format(name="q", desc="d", body="Answer: 4187."))
        out = self._check(instance)
        assert out.returncode == 1 and "'4187'" in out.stdout
