"""Tests for config module."""

import os
from pathlib import Path

import pytest
import yaml

from lrd.core.config import get_nested, load_config, substitute_env_vars


class TestSubstituteEnvVars:
    """Tests for environment variable substitution."""

    def test_simple_substitution(self) -> None:
        """Test simple ${VAR} substitution."""
        os.environ["TEST_VAR"] = "test_value"
        result = substitute_env_vars("key: ${TEST_VAR}")
        assert result == "key: test_value"
        del os.environ["TEST_VAR"]

    def test_missing_var_returns_empty(self) -> None:
        """Test that missing vars are replaced with empty string."""
        result = substitute_env_vars("key: ${NONEXISTENT_VAR}")
        assert result == "key: "

    def test_multiple_vars(self) -> None:
        """Test multiple variable substitutions."""
        os.environ["VAR1"] = "one"
        os.environ["VAR2"] = "two"
        result = substitute_env_vars("${VAR1}-${VAR2}")
        assert result == "one-two"
        del os.environ["VAR1"]
        del os.environ["VAR2"]

    def test_no_vars(self) -> None:
        """Test string without variables."""
        result = substitute_env_vars("plain text")
        assert result == "plain text"


class TestLoadConfig:
    """Tests for config loading."""

    def test_load_existing_config(self, temp_dir: Path) -> None:
        """Test loading an existing config file."""
        config_path = temp_dir / "config.yaml"
        config_path.write_text(yaml.dump({"key": "value"}))

        result = load_config(config_path)
        assert result == {"key": "value"}

    def test_load_missing_config(self, temp_dir: Path) -> None:
        """Test loading a missing config raises FileNotFoundError."""
        with pytest.raises(FileNotFoundError):
            load_config(temp_dir / "nonexistent.yaml")

    def test_load_with_env_substitution(self, temp_dir: Path) -> None:
        """Test config loading with env var substitution."""
        os.environ["API_KEY"] = "secret123"
        config_path = temp_dir / "config.yaml"
        config_path.write_text("llm:\n  api_key: ${API_KEY}")

        result = load_config(config_path)
        assert result["llm"]["api_key"] == "secret123"
        del os.environ["API_KEY"]


class TestGetNested:
    """Tests for nested config access."""

    def test_simple_get(self) -> None:
        """Test simple single-level get."""
        config = {"key": "value"}
        assert get_nested(config, "key") == "value"

    def test_nested_get(self) -> None:
        """Test nested multi-level get."""
        config = {"a": {"b": {"c": "deep"}}}
        assert get_nested(config, "a", "b", "c") == "deep"

    def test_missing_key_returns_default(self) -> None:
        """Test missing key returns default."""
        config = {"key": "value"}
        assert get_nested(config, "missing", default="default") == "default"

    def test_missing_nested_key(self) -> None:
        """Test missing nested key returns default."""
        config = {"a": {"b": "value"}}
        assert get_nested(config, "a", "c", default=None) is None


class TestPromptOverrides:
    """An instance may override any packaged prompt — evolution writes there."""

    def test_packaged_prompt_is_the_default(self) -> None:
        from lrd.templates import load_prompt

        assert "json" in load_prompt("tournament").lower()

    def test_instance_file_wins(self, temp_dir: Path) -> None:
        from lrd.templates import load_prompt

        prompts = temp_dir / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "tournament.md").write_text("MINE: {{ goal }}")

        assert load_prompt("tournament", _data_path=temp_dir, goal="x") == "MINE: x"

    def test_env_supplies_the_instance_when_no_path_is_passed(
        self, temp_dir: Path, monkeypatch
    ) -> None:
        """Subprocesses inherit LRD_DATA_PATH, so overrides follow them."""
        from lrd.templates import load_prompt

        prompts = temp_dir / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "tournament.md").write_text("FROM ENV")
        monkeypatch.setenv("LRD_DATA_PATH", str(temp_dir))

        assert load_prompt("tournament") == "FROM ENV"

    def test_an_explicit_path_beats_the_environment(self, temp_dir: Path, monkeypatch) -> None:
        """A routed task must read its experiment's prompts, not the instance's."""
        from lrd.templates import load_prompt

        for name, text in (("env", "FROM ENV"), ("experiment", "FROM EXPERIMENT")):
            (temp_dir / name / "prompts").mkdir(parents=True)
            (temp_dir / name / "prompts" / "tournament.md").write_text(text)
        monkeypatch.setenv("LRD_DATA_PATH", str(temp_dir / "env"))

        assert load_prompt("tournament", _data_path=temp_dir / "experiment") == "FROM EXPERIMENT"


class TestParseNode:
    """Frontmatter had to come from a file, which a node on a wire never does."""

    def test_it_splits_metadata_from_content(self) -> None:
        from lrd.core.frontmatter import parse_node

        metadata, content = parse_node("---\nid: x\ntitle: A\n---\nbody here\n")

        assert metadata == {"id": "x", "title": "A"}
        assert content.strip() == "body here"

    def test_plain_markdown_is_returned_unchanged(self) -> None:
        from lrd.core.frontmatter import parse_node

        metadata, content = parse_node("# just a heading\n")

        assert metadata == {}
        assert content == "# just a heading\n"

    def test_load_node_and_parse_node_agree(self, temp_dir) -> None:
        """They are one parse; a second copy would drift."""
        from lrd.core.frontmatter import load_node, parse_node

        text = "---\nid: y\n---\ncontent\n"
        path = temp_dir / "n.md"
        path.write_text(text)

        assert load_node(path) == parse_node(text)
