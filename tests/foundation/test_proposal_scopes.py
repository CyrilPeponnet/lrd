"""Opt-in scoped proposals (`evolution_scopes`): how it works, or what it knows."""

from __future__ import annotations

from pathlib import Path

from lrd.capabilities.evolution import SCOPES, build_proposal_goal
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


class TestScopedProposals:
    def test_a_scope_is_stated_only_when_given(self, lrd_workspace: Path) -> None:
        data = lrd_workspace / "data"
        assert "## Your scope" not in build_proposal_goal(data, "auto-1")
        goal = build_proposal_goal(data, "auto-1", scope="dom")
        assert "## Your scope" in goal and SCOPES["dom"] in goal

    def test_the_daemon_alternates_when_asked(self, tmp_path: Path) -> None:
        off = AgentDaemon(tmp_path / "a", DaemonConfig())
        assert off._next_scope() == ""
        on = AgentDaemon(tmp_path / "b", DaemonConfig(evolution_scopes=True))
        assert [on._next_scope() for _ in range(3)] == ["inv", "dom", "inv"]
