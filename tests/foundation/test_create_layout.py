"""Instance data layout: what is (and isn't) ignored by the instance repo."""

import subprocess
from pathlib import Path

from lrd.capabilities.create import _create_data_structure


def _ignored(repo: Path, rel: str) -> bool:
    return subprocess.run(["git", "check-ignore", "-q", rel], cwd=repo).returncode == 0


class TestDataGitignore:
    def test_core_memory_skill_is_not_ignored(self, temp_dir: Path) -> None:
        """Regression: an unanchored 'memory/' rule hid data/skills/core/memory/."""
        subprocess.run(["git", "init", "-q"], cwd=temp_dir, check=True)
        data = temp_dir / "data"
        _create_data_structure(data)
        (data / "skills" / "core" / "memory").mkdir(parents=True, exist_ok=True)
        (data / "skills" / "core" / "memory" / "SKILL.md").write_text("---\nname: memory\n---\n")
        (data / "workspace").mkdir(exist_ok=True)

        assert not _ignored(temp_dir, "data/skills/core/memory/SKILL.md")
        assert _ignored(temp_dir, "data/memory/entities/x.md")
        assert _ignored(temp_dir, "data/workspace/tasks/t/file")
