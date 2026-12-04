"""Executor profiles and per-task selection."""

import json
from pathlib import Path

import pytest

from lrd.engine import selection
from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from lrd.engine.executors.pi import PiExecutor
from lrd.engine.pool import ExecutorPool, ExecutorProfile

PROFILES = {
    "fast": {"adapter": "pi", "model": "haiku", "description": "Cheap. Mechanical edits."},
    "deep": {"adapter": "claude_code", "model": "sonnet", "description": "Strong reasoning."},
}


class TestProfiles:
    def test_parse_splits_metadata_from_config(self) -> None:
        profile = ExecutorProfile.from_dict("fast", PROFILES["fast"])
        assert profile.adapter == "pi"
        assert profile.description.startswith("Cheap")
        assert profile.config == {"model": "haiku"}  # description/adapter are not config

    def test_adapter_defaults_to_profile_name(self) -> None:
        profile = ExecutorProfile.from_dict("pi", {"model": "haiku"})
        assert profile.adapter == "pi"

    def test_summary_mentions_name_adapter_and_purpose(self) -> None:
        summary = ExecutorProfile.from_dict("fast", PROFILES["fast"]).summary()
        assert "fast" in summary and "pi" in summary and "Mechanical" in summary


class TestPool:
    def test_named_profiles_instantiate_the_right_adapters(self) -> None:
        pool = ExecutorPool.from_config(PROFILES, "deep")
        assert pool.default == "deep"
        assert isinstance(pool.get("fast"), PiExecutor)
        assert isinstance(pool.get("deep"), ClaudeCodeExecutor)
        assert pool.get("fast").model == "haiku"

    def test_instances_are_cached(self) -> None:
        pool = ExecutorPool.from_config(PROFILES, "deep")
        assert pool.get("fast") is pool.get("fast")

    def test_unknown_name_falls_back_to_default(self) -> None:
        pool = ExecutorPool.from_config(PROFILES, "deep")
        assert pool.resolve("nope") == "deep"
        assert isinstance(pool.get("nope"), ClaudeCodeExecutor)

    def test_legacy_single_executor_config_still_works(self) -> None:
        """The pre-pool form: `executor` names an adapter, not a profile."""
        pool = ExecutorPool.from_config(None, "pi", {"model": "haiku", "provider": "anthropic"})
        assert pool.names() == ["pi"]
        assert pool.default == "pi"
        assert pool.get().model == "haiku"

    def test_empty_config_defaults_to_claude_code(self) -> None:
        pool = ExecutorPool.from_config(None, "", None)
        assert pool.default == "claude_code"

    def test_describe_lists_every_profile(self) -> None:
        described = ExecutorPool.from_config(PROFILES, "deep").describe()
        assert "fast:" in described and "deep:" in described
        assert described.count("\n") == 1  # one line each

    def test_pool_needs_a_profile(self) -> None:
        with pytest.raises(ValueError, match="at least one profile"):
            ExecutorPool({}, "x")


class TestDetection:
    """Repo conventions pick the executor that reads them natively."""

    def _pool(self) -> ExecutorPool:
        return ExecutorPool.from_config(PROFILES, "deep")

    def test_claude_md_selects_claude_code_profile(self, temp_dir: Path) -> None:
        (temp_dir / "CLAUDE.md").write_text("# project")
        assert selection.detect_profile(temp_dir, self._pool()) == "deep"

    def test_agents_md_selects_pi_profile(self, temp_dir: Path) -> None:
        (temp_dir / "AGENTS.md").write_text("# project")
        assert selection.detect_profile(temp_dir, self._pool()) == "fast"

    def test_no_convention_file_gives_no_signal(self, temp_dir: Path) -> None:
        assert selection.detect_profile(temp_dir, self._pool()) is None

    def test_missing_or_unset_repo_is_safe(self, temp_dir: Path) -> None:
        assert selection.detect_profile("", self._pool()) is None
        assert selection.detect_profile(temp_dir / "nowhere", self._pool()) is None

    def test_detection_ignores_adapters_not_in_the_pool(self, temp_dir: Path) -> None:
        (temp_dir / "AGENTS.md").write_text("# project")
        only_claude = ExecutorPool.from_config({"deep": PROFILES["deep"]}, "deep")
        assert selection.detect_profile(temp_dir, only_claude) is None


class TestLLMSelection:
    def _pool(self) -> ExecutorPool:
        return ExecutorPool.from_config(PROFILES, "deep")

    def test_prompt_offers_every_profile(self) -> None:
        prompt = selection.build_selection_prompt("refactor the parser", self._pool())
        assert "refactor the parser" in prompt
        assert "fast:" in prompt and "deep:" in prompt
        assert '"executor"' in prompt

    def test_parses_a_valid_choice(self) -> None:
        answer = json.dumps({"executor": "fast", "reasoning": "trivial edit"})
        assert selection.parse_selection(answer, self._pool()) == "fast"

    def test_fenced_json_parses(self) -> None:
        answer = f"```json\n{json.dumps({'executor': 'deep'})}\n```"
        assert selection.parse_selection(answer, self._pool()) == "deep"

    def test_invented_or_unparseable_names_are_rejected(self) -> None:
        assert selection.parse_selection(json.dumps({"executor": "gpt9"}), self._pool()) is None
        assert selection.parse_selection("no json here", self._pool()) is None
        assert selection.parse_selection("", self._pool()) is None
