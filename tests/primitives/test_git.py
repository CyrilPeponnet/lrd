"""Tests for git module."""

from pathlib import Path

from lrd.core import git
from lrd.core.git import (
    branch,
    checkout,
    commit,
    get_current_branch,
    init,
    log,
)


class TestInit:
    """Tests for git init."""

    def test_init_new_repo(self, temp_dir: Path) -> None:
        """Test initializing a new repository."""
        result = init(cwd=temp_dir)
        assert result is True
        assert (temp_dir / ".git").exists()

    def test_init_existing_repo(self, temp_repo: Path) -> None:
        """Test init on existing repo returns False."""
        result = init(cwd=temp_repo)
        assert result is False  # Already exists


class TestCommit:
    """Tests for git commit."""

    def test_commit_with_changes(self, temp_repo: Path) -> None:
        """Test committing changes."""
        # Create a file
        (temp_repo / "test.txt").write_text("content")

        commit_hash = commit("test: add file", cwd=temp_repo)
        # Should return a commit hash (7+ chars)
        assert len(commit_hash) >= 7

    def test_empty_commit(self, temp_repo: Path) -> None:
        """Test empty commit with allow_empty."""
        commit_hash = commit("test: empty commit", cwd=temp_repo, allow_empty=True)
        assert len(commit_hash) >= 7


class TestLog:
    """Tests for git log."""

    def test_log_with_commits(self, temp_repo: Path) -> None:
        """Test log with existing commits."""
        # Create some commits
        commit("test: first commit", cwd=temp_repo, allow_empty=True)
        commit("test: second commit", cwd=temp_repo, allow_empty=True)

        entries = log(n=10, cwd=temp_repo)
        assert len(entries) >= 2
        assert all("hash" in e and "msg" in e for e in entries)

    def test_log_empty_repo(self, temp_dir: Path) -> None:
        """Test log on repo with no commits."""
        init(cwd=temp_dir)
        entries = log(n=10, cwd=temp_dir)
        assert entries == []


class TestBranch:
    """Tests for branch operations."""

    def test_create_branch(self, temp_repo: Path) -> None:
        """Test creating a new branch."""
        # Need at least one commit first
        commit("initial", cwd=temp_repo, allow_empty=True)

        result = branch("test-branch", cwd=temp_repo)
        assert result is True

    def test_create_existing_branch(self, temp_repo: Path) -> None:
        """Test creating an existing branch returns False."""
        commit("initial", cwd=temp_repo, allow_empty=True)
        branch("test-branch", cwd=temp_repo)

        result = branch("test-branch", cwd=temp_repo)
        assert result is False


class TestCheckout:
    """Tests for checkout."""

    def test_checkout_branch(self, temp_repo: Path) -> None:
        """Test checking out a branch."""
        commit("initial", cwd=temp_repo, allow_empty=True)
        branch("test-branch", cwd=temp_repo)

        result = checkout("test-branch", cwd=temp_repo)
        assert result is True
        assert get_current_branch(cwd=temp_repo) == "test-branch"


class TestCurrentBranch:
    """Tests for current branch detection."""

    def test_get_current_branch(self, temp_repo: Path) -> None:
        """Test getting current branch name."""
        commit("initial", cwd=temp_repo, allow_empty=True)

        current = get_current_branch(cwd=temp_repo)
        assert current in ("main", "master")  # Depends on git config


class TestReadTreeBatches:
    """One `cat-file --batch` for the tree, not one process per file.

    The per-file version cost a process each — ~3ms of fork/exec plus ~14ms of
    git startup — so a thirty-file tree spent half a second creating
    processes. The batch protocol is size-delimited in BYTES, which is the
    part that has to be right: decoding before counting mis-splits any object
    holding a multi-byte character.
    """

    @staticmethod
    def _repo(root: Path, files: dict[str, str]) -> None:
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "t@lrd"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
        for name, body in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(body)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "seed"], cwd=root, check=True, capture_output=True)

    def test_multibyte_content_is_not_split(self, temp_dir: Path) -> None:
        """The header counts bytes; 'café ☕' is 9 bytes of 6 characters."""
        files = {
            "a.md": "café ☕ first\n",
            "b.md": "second — with an em dash\n",
            "c.md": "🎉" * 50 + "\n",
        }
        self._repo(temp_dir, files)
        assert git.read_tree("HEAD", temp_dir) == files

    def test_an_empty_file_does_not_desynchronise_the_stream(self, temp_dir: Path) -> None:
        """A zero-length blob still gets its trailing newline."""
        files = {"empty.txt": "", "after.md": "must still be read\n"}
        self._repo(temp_dir, files)
        assert git.read_tree("HEAD", temp_dir) == files

    def test_nested_paths_and_many_files(self, temp_dir: Path) -> None:
        files = {f"d{i % 4}/f{i}.md": f"node {i}\n" + "x" * (i * 7) for i in range(40)}
        self._repo(temp_dir, files)
        assert git.read_tree("HEAD", temp_dir) == files

    def test_a_missing_ref_is_empty_not_an_error(self, temp_dir: Path) -> None:
        self._repo(temp_dir, {"a.md": "x\n"})
        assert git.read_tree("refs/nope", temp_dir) == {}

    def test_a_missing_repository_is_empty(self, temp_dir: Path) -> None:
        assert git.read_tree("HEAD", temp_dir / "absent") == {}


class TestResolve:
    """The cheap cache key: a commit id, not a whole tree."""

    def test_resolves_a_ref_to_a_commit(self, temp_dir: Path) -> None:
        TestReadTreeBatches._repo(temp_dir, {"a.md": "x\n"})
        commit = git.resolve("HEAD", temp_dir)
        assert len(commit) == 40
        assert commit == git.head(temp_dir)

    def test_an_unknown_ref_resolves_to_empty(self, temp_dir: Path) -> None:
        TestReadTreeBatches._repo(temp_dir, {"a.md": "x\n"})
        assert git.resolve("refs/nope", temp_dir) == ""

    def test_a_missing_repository_resolves_to_empty(self, temp_dir: Path) -> None:
        assert git.resolve("HEAD", temp_dir / "absent") == ""
