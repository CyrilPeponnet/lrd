"""Tests for skills foundation module."""

from pathlib import Path

import pytest

from lrd.capabilities.skills import (
    CORE_SKILL_NAMES,
    create_skill,
    install_core_skills,
    load_skills,
)


class TestLoadSkills:
    """Tests for loading skills."""

    def test_load_existing_skills(self, lrd_workspace: Path) -> None:
        """Test loading skills from directory."""
        skills_path = lrd_workspace / "data" / "skills"

        # Create a test skill
        create_skill(
            skills_path=skills_path,
            name="test-skill",
            description="A test skill",
            triggers=["test"],
            content="Instructions here",
        )

        skills = load_skills(skills_path)
        assert len(skills) >= 1
        assert any(s.name == "test-skill" for s in skills)

    def test_load_empty_directory(self, temp_dir: Path) -> None:
        """Test loading from empty directory."""
        skills = load_skills(temp_dir)
        assert skills == []

    def test_load_with_level_2(self, lrd_workspace: Path) -> None:
        """Test loading skills with content (level 2)."""
        skills_path = lrd_workspace / "data" / "skills"

        create_skill(
            skills_path=skills_path,
            name="content-skill",
            description="Skill with content",
            triggers=[],
            content="These are the instructions.",
        )

        skills = load_skills(skills_path, level=2)
        skill = next((s for s in skills if s.name == "content-skill"), None)

        assert skill is not None
        assert "instructions" in skill.content.lower()


class TestCreateSkill:
    """Tests for skill creation."""

    def test_create_basic_skill(self, lrd_workspace: Path) -> None:
        """Test creating a basic skill."""
        skills_path = lrd_workspace / "data" / "skills"

        skill = create_skill(
            skills_path=skills_path,
            name="new-skill",
            description="A new skill",
            triggers=["new", "create"],
            content="Step by step instructions",
        )

        assert skill.path is not None
        assert skill.path.exists()
        assert skill.path.name == "SKILL.md"

    def test_create_skill_in_category(self, lrd_workspace: Path) -> None:
        """Test creating a skill in specific category."""
        skills_path = lrd_workspace / "data" / "skills"

        skill = create_skill(
            skills_path=skills_path,
            name="example-skill",
            description="Skill with examples",
            triggers=[],
            content="Instructions\n\n## Examples\n\nExample usage here",
            category="core",
        )

        assert skill.path is not None
        content = skill.path.read_text()
        assert "Example" in content


class TestInstallCoreSkills:
    """Tests for installing core skills."""

    def test_install_core_skills(self, lrd_workspace: Path) -> None:
        """Test that core skills are installed."""
        skills_path = lrd_workspace / "data" / "skills"

        installed = install_core_skills(skills_path)

        # Every core and domain skill, and nothing else. A count alone breaks
        # whenever a skill is added and says nothing about which one is wrong.
        from lrd.capabilities.skills import CORE_SKILL_NAMES, DOMAIN_SKILL_NAMES

        assert {s.name for s in installed} == {*CORE_SKILL_NAMES, *DOMAIN_SKILL_NAMES}

        # Check each core skill exists
        skills = load_skills(skills_path)
        skill_names = {s.name for s in skills}

        # The bootstrap four, and nothing else. A skill costs its description
        # in every run whether or not it is used, and a model choosing among
        # eight — two of them for infrastructure this instance cannot reach —
        # is likelier to reach for the wrong one.
        assert skill_names == set(CORE_SKILL_NAMES)

    def test_extras_are_installed_beside_the_core_set(self, lrd_workspace: Path) -> None:
        """`fleet` on an instance that has a remote, or anything asked for."""
        skills_path = lrd_workspace / "data" / "skills"

        install_core_skills(skills_path, extras=["fleet"])

        assert {s.name for s in load_skills(skills_path)} == {*CORE_SKILL_NAMES, "fleet"}

    def test_an_unknown_extra_is_ignored_not_fatal(self, lrd_workspace: Path) -> None:
        """A typo in a config must not stop an instance being created."""
        skills_path = lrd_workspace / "data" / "skills"

        installed = install_core_skills(skills_path, extras=["no-such-skill"])

        assert {s.name for s in installed} == set(CORE_SKILL_NAMES)

    def test_the_domain_examples_ship_but_are_not_defaults(self, lrd_workspace: Path) -> None:
        """Both declare reach no template can honestly claim on a new machine."""
        from lrd.capabilities.skills import bundled_skills

        available = bundled_skills()
        for name in ("incident-management", "observability", "children", "fleet"):
            assert name in available, f"{name} should still ship"

        installed = {s.name for s in install_core_skills(lrd_workspace / "data" / "skills")}
        assert not (installed & {"incident-management", "observability", "children", "fleet"})


class TestSkillContent:
    """Tests for skill content loading."""

    def test_load_content_method(self, lrd_workspace: Path) -> None:
        """Test loading skill content via load_content method."""
        skills_path = lrd_workspace / "data" / "skills"

        create_skill(
            skills_path=skills_path,
            name="format-skill",
            description="A skill for testing formatting",
            triggers=[],
            content="Full instructions here",
        )

        # Load at level 1 (metadata only)
        skills = load_skills(skills_path, level=1)
        skill = next((s for s in skills if s.name == "format-skill"), None)

        assert skill is not None
        assert skill.content == ""  # Not loaded at level 1

        # Now load content
        content = skill.load_content()
        assert "Full instructions" in content
        assert skill.level == 2


class TestSpecFrontmatter:
    """Agent Skills standard: six top-level fields, LRD's extras in metadata."""

    def _write(self, path: Path, frontmatter: str, body: str = "Body.") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}---\n{body}\n")
        return path

    def test_reads_extras_from_metadata(self, temp_dir: Path) -> None:
        from lrd.capabilities.skills import Skill

        path = self._write(
            temp_dir / "domain" / "deploy" / "SKILL.md",
            "name: deploy\n"
            "description: Deploy things. Use when shipping.\n"
            "license: MIT\n"
            "compatibility: Requires kubectl\n"
            "metadata:\n"
            "  version: '1.0'\n"
            "  lrd-triggers: deploy, ship, rollout\n"
            "  lrd-requires: memory\n",
        )
        skill = Skill.from_file(path, level=2)
        assert skill.triggers == ["deploy", "ship", "rollout"]
        assert skill.requirements == ["memory"]
        assert skill.metadata["compatibility"] == "Requires kubectl"
        assert skill.metadata["category"] == "domain"

    def test_pre_migration_skills_still_load(self, temp_dir: Path) -> None:
        """Instances created before the migration have the old lists on disk."""
        from lrd.capabilities.skills import Skill

        path = self._write(
            temp_dir / "core" / "legacy" / "SKILL.md",
            "name: legacy\n"
            "description: An old skill.\n"
            "category: core\n"
            "triggers:\n  - old\n  - style\n"
            "dependencies:\n  - memory\n",
        )
        skill = Skill.from_file(path, level=2)
        assert skill.triggers == ["old", "style"]
        assert skill.requirements == ["memory"]

    def test_standard_skill_from_another_harness_loads(self, temp_dir: Path) -> None:
        """A skill with only the required fields — the common case elsewhere."""
        from lrd.capabilities.skills import Skill

        path = self._write(
            temp_dir / "domain" / "pdf-processing" / "SKILL.md",
            "name: pdf-processing\ndescription: Extract PDF text. Use when handling PDFs.\n",
        )
        skill = Skill.from_file(path, level=2)
        assert skill.name == "pdf-processing"
        assert skill.triggers == [] and skill.requirements == []

    def test_created_skills_are_spec_compliant(self, temp_dir: Path) -> None:
        from lrd.capabilities.skills import create_skill

        skills_ref = pytest.importorskip("skills_ref")
        skill = create_skill(
            temp_dir,
            "Rollout Canary",
            "Ship a canary. Use when deploying.",
            triggers=["canary", "deploy"],
            content="# Canary\n\nSteps.",
            requirements=["memory"],
            license="MIT",
            compatibility="Requires kubectl",
        )
        assert skill.name == "rollout-canary"  # slugified to match its directory
        assert skill.path is not None
        assert skills_ref.validate(skill.path.parent) == []
        assert skills_ref.read_properties(skill.path.parent).metadata["lrd-triggers"] == (
            "canary, deploy"
        )


class TestDeclaredReach:
    """`lrd-needs` withholds a skill an instance cannot actually run.

    The mechanism has always been there and no *shipped* skill declares
    anything, which reads like an oversight and is not one: a template cannot
    honestly name deployment-specific reach. `incident-management` says its
    examples use kubectl; `observability` says it needs a Prometheus somewhere.
    Neither is a token that is true everywhere the template is installed, and
    declaring one would withhold the skill from instances that could use it.

    Reach is declared where it is known — on an instance's own skills, and on
    the offers it publishes — so these tests carry the data the templates
    cannot.
    """

    def _skill(self, tmp: Path, name: str, needs: str) -> Path:
        d = tmp / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Does {name}.\n"
            f"metadata:\n  lrd-needs: {needs}\n---\n# {name}\n"
        )
        return d

    def test_a_skill_is_withheld_when_its_reach_is_absent(self, temp_dir: Path) -> None:
        from lrd.capabilities.skills import load_skills, usable_skills

        self._skill(temp_dir, "restore-db", "cmd:psql-not-installed-here")
        skills = load_skills(temp_dir, level=1)

        usable, withheld = usable_skills(skills, declared=[])

        assert [s.name for s in usable] == []
        assert [(s.name, m) for s, m in withheld] == [
            ("restore-db", ["cmd:psql-not-installed-here"])
        ]

    def test_an_operator_declaration_satisfies_it(self, temp_dir: Path) -> None:
        """Tokens the operator vouches for cover what probing cannot see."""
        from lrd.capabilities.skills import load_skills, usable_skills

        self._skill(temp_dir, "deploy", "prod-credentials")
        skills = load_skills(temp_dir, level=1)

        usable, withheld = usable_skills(skills, declared=["prod-credentials"])

        assert [s.name for s in usable] == ["deploy"]
        assert withheld == []

    def test_a_probeable_token_is_checked_against_the_machine(self, temp_dir: Path) -> None:
        """`cmd:` is answered by PATH, not by anyone's say-so."""
        from lrd.capabilities.skills import load_skills, usable_skills

        self._skill(temp_dir, "uses-sh", "cmd:sh")
        skills = load_skills(temp_dir, level=1)

        usable, _ = usable_skills(skills, declared=[])

        assert [s.name for s in usable] == ["uses-sh"]

    def test_a_skill_that_needs_nothing_is_always_usable(self, temp_dir: Path) -> None:
        from lrd.capabilities.skills import load_skills, usable_skills

        d = temp_dir / "plain"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: plain\ndescription: Plain.\n---\n# plain\n")

        usable, withheld = usable_skills(load_skills(temp_dir, level=1), declared=[])

        assert [s.name for s in usable] == ["plain"] and withheld == []


class TestBundledSkillsAreDiscoverable:
    """`lrd skills install` offers what shipped, read from the bundle."""

    def test_every_shipped_skill_is_listed(self) -> None:
        from lrd.capabilities.skills import bundled_skills

        found = bundled_skills()
        assert set(found) == {
            *CORE_SKILL_NAMES,
            "fleet",
            "children",
            "incident-management",
            "observability",
        }
        assert found["fleet"] == "core"
        assert found["observability"] == "domain"

    def test_a_new_bundled_skill_needs_no_list_update(self, tmp_path, monkeypatch) -> None:
        """Read from the bundle, not a hand-kept constant."""
        from lrd.capabilities import skills as skills_mod

        bundle = tmp_path / "skills"
        (bundle / "invented").mkdir(parents=True)
        (bundle / "invented" / "SKILL.md").write_text(
            "---\nname: invented\ndescription: A skill that did not exist before.\n---\n\nBody.\n"
        )
        monkeypatch.setattr(skills_mod, "_get_bundled_skills_path", lambda: bundle)
        assert "invented" in skills_mod.bundled_skills()


class TestFederatedChildrenGetTheFleetSkill:
    """A child of a federated parent inherits the remote, so it gets the skill."""

    @staticmethod
    def _parent(root, remote: str):
        import yaml

        root.mkdir(parents=True, exist_ok=True)
        (root / "config.yaml").write_text(
            yaml.dump({"daemon": {"connectors": {"fleet": {"remote": remote}}}})
        )
        return root

    def test_a_federated_parent_passes_fleet_on(self, tmp_path) -> None:
        from lrd.capabilities.create import _parent_is_federated

        assert _parent_is_federated(self._parent(tmp_path / "p", "git@example:fleet.git"))

    def test_an_unfederated_parent_does_not(self, tmp_path) -> None:
        from lrd.capabilities.create import _parent_is_federated

        assert not _parent_is_federated(self._parent(tmp_path / "p", ""))

    def test_a_missing_config_is_not_federated(self, tmp_path) -> None:
        """A wrong path must read as 'no remote', not raise during create."""
        from lrd.capabilities.create import _parent_is_federated

        assert not _parent_is_federated(tmp_path / "nowhere")
