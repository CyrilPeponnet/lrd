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


class TestANewInstanceCanDoWork:
    def test_its_executor_is_not_left_in_plan_mode(self, temp_dir: Path) -> None:
        """Catches: a fresh `lrd create` whose Claude Code ran in `plan`, the
        adapter's default, and only described every task it was given."""
        import yaml

        from lrd.capabilities.create import _create_default_config
        from lrd.engine.pool import ExecutorPool
        from lrd.runtime.daemon import config_from_dict

        _create_default_config(temp_dir / "config.yaml", "a-01")
        config = config_from_dict(yaml.safe_load((temp_dir / "config.yaml").read_text())["daemon"])
        pool = ExecutorPool.from_config(config.executors, config.executor, config.executor_config)

        assert pool.get().permission_mode == "bypassPermissions"
