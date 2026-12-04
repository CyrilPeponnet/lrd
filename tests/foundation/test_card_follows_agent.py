"""The card follows a merged `agent.md`, and never a changed identity.

`offers:` is Tier 2 state, so an instance may grow its advertised scope
through the ordinary evolution gates. The merge that lands it can happen in
another process — `lrd evolution merge` is the human-approved path — and the
daemon cached the agent at startup, so a merged offer sat on disk and never
reached the wire. The card claims in its own docstring to be "rebuilt every
cycle"; this holds it to that for the offers too, not only for the capability
tokens it was already re-probing.
"""

from __future__ import annotations

from pathlib import Path

from lrd.identity.agent import create_agent, load_agent, save_agent
from lrd.runtime.daemon import AgentDaemon, DaemonConfig

OFFER = {
    "id": "security-review",
    "name": "Security review",
    "description": "Review a diff for injection, authz and secret-handling defects.",
    "tags": ["security", "review"],
}


def _instance(tmp: Path) -> Path:
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    agent = create_agent(name="a-01", data_path=data, specialty="general work")
    save_agent(agent, data / "agent.md")
    return data


def _daemon(data: Path) -> AgentDaemon:
    daemon = AgentDaemon(data, DaemonConfig())
    daemon._agent = load_agent(data / "agent.md")
    return daemon


class TestCardFollowsAgent:
    def test_an_offer_merged_after_startup_is_published(self, temp_dir: Path) -> None:
        data = _instance(temp_dir)
        daemon = _daemon(data)
        assert not [o for o in daemon.fleet_offers() if o["id"] == "security-review"]

        # What `lrd evolution merge` does, from another process entirely.
        merged = load_agent(data / "agent.md")
        merged.offers = [OFFER]
        save_agent(merged, data / "agent.md")

        published = daemon.fleet_offers()
        assert [o["id"] for o in published] == ["security-review"]

    def test_identity_is_never_taken_from_the_file(self, temp_dir: Path) -> None:
        # A card whose fingerprint disagrees with the key signing its work is
        # worse than a stale card. Evolution may change what this instance
        # says it does, never who it is.
        data = _instance(temp_dir)
        daemon = _daemon(data)
        real = daemon._agent

        impostor = load_agent(data / "agent.md")
        impostor.name = "b-01"
        impostor.fingerprint = "SHA256:not-mine"
        impostor.offers = [OFFER]
        save_agent(impostor, data / "agent.md")

        advertised = daemon._advertised()
        assert advertised.name == real.name
        assert advertised.fingerprint == real.fingerprint
        assert advertised.offers == [OFFER]  # the advertisement still follows

    def test_an_unreadable_file_keeps_the_last_good_card(self, temp_dir: Path) -> None:
        data = _instance(temp_dir)
        merged = load_agent(data / "agent.md")
        merged.offers = [OFFER]
        save_agent(merged, data / "agent.md")
        daemon = _daemon(data)

        # The daemon reads this while other processes write it; a half-written
        # file must not blank the card.
        (data / "agent.md").write_text("---\nnot: [valid")

        assert daemon._advertised() is daemon._agent
        assert daemon.fleet_offers()  # still advertising something

    def test_sighup_reloads_the_identity_not_only_the_schedules(self, temp_dir: Path) -> None:
        data = _instance(temp_dir)
        daemon = _daemon(data)

        merged = load_agent(data / "agent.md")
        merged.persona = "sharpened by an experiment"
        save_agent(merged, data / "agent.md")

        daemon._reload_agent()
        assert daemon._agent.persona == "sharpened by an experiment"
