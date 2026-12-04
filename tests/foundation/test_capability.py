"""Capability tokens: what an instance can do, and which skills it may run."""

from pathlib import Path

import pytest

from lrd.capabilities.skills import Skill, stage_skills, usable_skills
from lrd.core.capability import clear_cache, satisfied, unmet


@pytest.fixture(autouse=True)
def _fresh_probes() -> None:
    clear_cache()


class TestProbing:
    def test_command_on_path(self) -> None:
        assert satisfied("cmd:git")
        assert not satisfied("cmd:definitely-not-installed-xyz")

    def test_environment_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LRD_TEST_TOKEN", "value")
        monkeypatch.setenv("LRD_TEST_BLANK", "   ")
        assert satisfied("env:LRD_TEST_TOKEN")
        assert not satisfied("env:LRD_TEST_BLANK")  # set but empty is not usable
        assert not satisfied("env:LRD_TEST_ABSENT")

    def test_unknown_kinds_need_an_operator(self) -> None:
        """Fail closed: a skill needing a GPU stays withheld until someone says so."""
        assert not satisfied("gpu:cuda")
        assert satisfied("gpu:cuda", declared=["gpu:cuda"])
        assert satisfied("repo", declared=["repo"])

    def test_malformed_net_token_is_not_satisfied(self) -> None:
        assert not satisfied("net:nohostport")
        assert not satisfied("net:host:notaport")

    def test_unmet_reports_only_what_is_missing(self) -> None:
        assert unmet(["cmd:git", "cmd:nope-xyz", "repo"], declared=["repo"]) == ["cmd:nope-xyz"]
        assert unmet([]) == []

    def test_results_are_cached(self) -> None:
        from lrd.core import capability

        calls = []
        original = capability._probe

        def counting(token: str) -> bool:
            calls.append(token)
            return original(token)

        capability._probe = counting  # type: ignore[assignment]
        try:
            assert satisfied("cmd:git") is satisfied("cmd:git")
            assert calls == ["cmd:git"]  # probed once, not per task
        finally:
            capability._probe = original  # type: ignore[assignment]


class TestUsableSkills:
    def _skill(self, name: str, needs: list[str]) -> Skill:
        return Skill(name=name, description="d", triggers=[], content="c", needs=needs)

    def test_splits_on_missing_capabilities(self) -> None:
        skills = [
            self._skill("plain", []),
            self._skill("gitty", ["cmd:git"]),
            self._skill("k8s", ["cmd:kubectl-nope-xyz"]),
        ]
        usable, withheld = usable_skills(skills)
        assert [s.name for s in usable] == ["plain", "gitty"]
        assert [(s.name, missing) for s, missing in withheld] == [("k8s", ["cmd:kubectl-nope-xyz"])]

    def test_declared_capability_unlocks_a_skill(self) -> None:
        skills = [self._skill("audit", ["cluster:prod"])]
        assert usable_skills(skills)[1]  # withheld without the assertion
        usable, withheld = usable_skills(skills, declared=["cluster:prod"])
        assert [s.name for s in usable] == ["audit"] and withheld == []


class TestStaging:
    def _write_skill(self, root: Path, name: str) -> Skill:
        path = root / "domain" / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ndescription: Does {name}.\n---\nBody.\n")
        (path.parent / "references").mkdir()
        (path.parent / "references" / "MORE.md").write_text("detail")
        return Skill.from_file(path, level=1)

    def test_staged_tree_is_found_by_a_plain_walk(self, temp_dir: Path) -> None:
        """A symlinked stage is invisible to walks that don't follow links."""
        skills = [self._write_skill(temp_dir / "skills", "alpha")]
        stage = temp_dir / "stage"

        assert stage_skills(skills, stage, ".claude/skills") == ["alpha"]
        found = [p.parent.name for p in stage.rglob("SKILL.md")]
        assert found == ["alpha"]
        # Bundled resources travel with the skill
        assert (stage / ".claude" / "skills" / "alpha" / "references" / "MORE.md").exists()

    def test_stage_is_rebuilt_each_run(self, temp_dir: Path) -> None:
        first = [self._write_skill(temp_dir / "skills", "alpha")]
        second = [self._write_skill(temp_dir / "skills", "beta")]
        stage = temp_dir / "stage"

        stage_skills(first, stage, "skills")
        stage_skills(second, stage, "skills")
        assert [p.parent.name for p in stage.rglob("SKILL.md")] == ["beta"]

    def test_editing_a_staged_skill_leaves_the_original_alone(self, temp_dir: Path) -> None:
        """Harness changes belong to the evolution gate, not to a task in flight."""
        skill = self._write_skill(temp_dir / "skills", "alpha")
        stage = temp_dir / "stage"
        stage_skills([skill], stage, "skills")

        (stage / "skills" / "alpha" / "SKILL.md").write_text("tampered")
        assert skill.path is not None
        assert "tampered" not in skill.path.read_text()
