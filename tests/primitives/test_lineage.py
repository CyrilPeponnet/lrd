"""Tests for lineage tracking."""

from datetime import datetime
from pathlib import Path

import pytest

from lrd.capabilities.lineage import (
    Lineage,
    LineageChild,
    LineageFramework,
    LineageParent,
    add_child,
    get_ancestry,
    get_lineage_tree,
    load_lineage,
    save_lineage,
)


@pytest.fixture
def sample_lineage():
    """Create a sample lineage for testing."""
    return Lineage(
        id="SHA256:abc123",
        name="test-agent",
        created=datetime(2025, 2, 7, 10, 30, 0),
        generation=1,
        parent=LineageParent(
            name="lrd-core",
            fingerprint="SHA256:parent123",
            repo="git@github.com:org/lrd-core.git",
        ),
        framework=LineageFramework(
            parent_source="git@github.com:org/lrd-core.git",
            root_source="git@github.com:org/lrd-core.git",
            subtree_prefix="lrd",
            parent_commit="def456",
            root_commit="def456",
            last_parent_sync=datetime(2025, 2, 7, 8, 0, 0),
            last_root_sync=datetime(2025, 2, 7, 8, 0, 0),
        ),
        children=[],
    )


class TestSaveLoadLineage:
    """Tests for save_lineage and load_lineage."""

    def test_save_and_load(self, tmp_path: Path, sample_lineage: Lineage):
        """Test saving and loading lineage."""
        lineage_path = tmp_path / "lineage.yaml"

        save_lineage(sample_lineage, lineage_path)
        assert lineage_path.exists()

        loaded = load_lineage(lineage_path)
        assert loaded is not None
        assert loaded.id == sample_lineage.id
        assert loaded.name == sample_lineage.name
        assert loaded.generation == sample_lineage.generation

    def test_load_with_parent(self, tmp_path: Path, sample_lineage: Lineage):
        """Test loading lineage preserves parent info."""
        lineage_path = tmp_path / "lineage.yaml"
        save_lineage(sample_lineage, lineage_path)

        loaded = load_lineage(lineage_path)
        assert loaded is not None
        assert loaded.parent is not None
        assert loaded.parent.name == "lrd-core"
        assert loaded.parent.repo == "git@github.com:org/lrd-core.git"

    def test_load_with_framework(self, tmp_path: Path, sample_lineage: Lineage):
        """Test loading lineage preserves framework info."""
        lineage_path = tmp_path / "lineage.yaml"
        save_lineage(sample_lineage, lineage_path)

        loaded = load_lineage(lineage_path)
        assert loaded is not None
        assert loaded.framework.subtree_prefix == "lrd"
        assert loaded.framework.parent_commit == "def456"

    def test_load_nonexistent(self, tmp_path: Path):
        """Test loading non-existent file returns None."""
        lineage_path = tmp_path / "nonexistent.yaml"
        result = load_lineage(lineage_path)
        assert result is None


class TestAddChild:
    """Tests for add_child."""

    def test_add_child(self, tmp_path: Path, sample_lineage: Lineage):
        """Test adding a child to lineage."""
        lineage_path = tmp_path / "lineage.yaml"
        save_lineage(sample_lineage, lineage_path)

        result = add_child(
            lineage_path,
            child_name="child-agent",
            child_fingerprint="SHA256:child123",
            child_repo="git@github.com:org/child.git",
        )
        assert result is True

        loaded = load_lineage(lineage_path)
        assert loaded is not None
        assert len(loaded.children) == 1
        assert loaded.children[0].name == "child-agent"

    def test_add_duplicate_child(self, tmp_path: Path, sample_lineage: Lineage):
        """Test adding duplicate child returns False."""
        lineage_path = tmp_path / "lineage.yaml"
        save_lineage(sample_lineage, lineage_path)

        # Add first time
        add_child(lineage_path, "child", "SHA256:child123", "repo")

        # Try to add again with same fingerprint
        result = add_child(lineage_path, "child2", "SHA256:child123", "repo2")
        assert result is False


class TestGetLineageTree:
    """Tests for get_lineage_tree."""

    def test_basic_tree(self, sample_lineage: Lineage):
        """Test generating tree text."""
        tree = get_lineage_tree(sample_lineage)

        assert "test-agent" in tree
        assert "(gen 1)" in tree
        assert "Parent: lrd-core" in tree
        assert "Framework:" in tree

    def test_tree_with_children(self, sample_lineage: Lineage):
        """Test tree includes children."""
        sample_lineage.children.append(
            LineageChild(
                name="child-1",
                fingerprint="SHA256:child1",
                repo="repo1",
                created=datetime.now(),
            )
        )

        tree = get_lineage_tree(sample_lineage)
        assert "Children (1)" in tree
        assert "child-1" in tree


class TestGetAncestry:
    """Tests for get_ancestry."""

    def test_get_ancestry(self, tmp_path: Path, sample_lineage: Lineage):
        """Test getting ancestry list."""
        lineage_path = tmp_path / "lineage.yaml"
        save_lineage(sample_lineage, lineage_path)

        ancestors = get_ancestry(lineage_path)
        assert "lrd-core" in ancestors

    def test_get_ancestry_no_file(self, tmp_path: Path):
        """Test ancestry returns empty for missing file."""
        ancestors = get_ancestry(tmp_path / "missing.yaml")
        assert ancestors == []


class TestChildInstanceDependencies:
    """A child vendors the framework, so it must declare what the framework imports.

    Not `lrd` itself: the code arrives by git subtree rather than from an
    index. That makes the two lists independent and therefore able to drift —
    which they had, in both directions at once. The child named `httpx`, which
    nothing has imported since v0.5 removed the provider layer, and omitted
    jinja2, rich and the rest, which the framework imports on every run.
    """

    @staticmethod
    def _generated(tmp_path: Path) -> str:
        from lrd.capabilities.create import _create_pyproject

        out = tmp_path / "pyproject.toml"
        _create_pyproject(out, "child-01")
        return out.read_text()

    @staticmethod
    def _deps(text: str) -> set[str]:
        import re

        block = re.search(r"dependencies = \[(.*?)\]", text, re.S)
        assert block, "no dependencies block"
        return {m.group(1) for m in re.finditer(r'"([A-Za-z0-9_.-]+)', block.group(1))}

    def test_the_child_declares_what_the_framework_imports(self, temp_dir: Path) -> None:
        root = Path(__file__).resolve().parents[2] / "pyproject.toml"
        parent_deps = self._deps(root.read_text())
        child_deps = self._deps(self._generated(temp_dir))
        assert child_deps == parent_deps, (
            f"child missing {parent_deps - child_deps}, "
            f"child has extra {child_deps - parent_deps}"
        )

    def test_the_python_floor_matches_the_framework(self, temp_dir: Path) -> None:
        """A lower floor lets a child install and then fail to import."""
        import re

        root = Path(__file__).resolve().parents[2] / "pyproject.toml"
        want = re.search(r'requires-python = "([^"]+)"', root.read_text())
        got = re.search(r'requires-python = "([^"]+)"', self._generated(temp_dir))
        assert want and got
        assert got.group(1) == want.group(1)

    def test_no_dependency_is_unimported(self, temp_dir: Path) -> None:
        """Every declared dependency is imported somewhere in lrd/."""
        lrd_root = Path(__file__).resolve().parents[2] / "lrd"
        import ast

        modules = {"pyyaml": "yaml", "rich-argparse": "rich_argparse"}
        imported: set[str] = set()
        for f in lrd_root.rglob("*.py"):
            for n in ast.walk(ast.parse(f.read_text())):
                if isinstance(n, ast.Import):
                    imported |= {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
                    imported.add(n.module.split(".")[0])

        for dep in self._deps(self._generated(temp_dir)):
            module = modules.get(dep, dep.replace("-", "_"))
            assert module in imported, f"{dep} is declared but never imported"
