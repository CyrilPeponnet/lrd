"""What an instance publishes about itself, and what a peer reads back.

Two things are being held here. The card must validate as an A2A AgentCard —
`fleet.build_card` claims the document "goes behind a host unchanged", and a
claim like that is worth only as much as the test that checks it. And the card
must advertise **offers**, not this instance's SKILL.md files: those get finer
as the instance learns, so publishing them made every successful evolution
degrade the card.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lrd.federation import ledger
from lrd.federation.fleet import (
    A2A_VERSION,
    GIT_BINDING,
    LRD_EXTENSION_URI,
    agent_skill,
    build_card,
    card_extension,
    offer_reach,
)
from lrd.federation.queue import Task

# Every member A2A v1.0 marks REQUIRED on an AgentCard (specification/a2a.proto).
# Missing one is the difference between "an A2A card" and "JSON that resembles
# one", which is exactly the claim `build_card`'s docstring makes.
REQUIRED_CARD_FIELDS = (
    "name",
    "description",
    "supportedInterfaces",
    "version",
    "capabilities",
    "defaultInputModes",
    "defaultOutputModes",
    "skills",
)

# Required on each AgentInterface, and on each AgentSkill.
REQUIRED_INTERFACE_FIELDS = ("url", "protocolBinding", "protocolVersion")
REQUIRED_SKILL_FIELDS = ("id", "name", "description", "tags")


def a_card(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": "alice",
        "description": "Reviews changes for security defects.",
        "fingerprint": "SHA256:abc",
        "public_key": "ssh-ed25519 AAAA",
        "ref": "refs/lrd/alice",
    }
    base.update(kwargs)
    return build_card(**base)


class TestA2ACompliance:
    def test_every_required_member_is_present(self) -> None:
        card = a_card()
        assert not [field for field in REQUIRED_CARD_FIELDS if field not in card]

    def test_the_interface_says_where_and_over_what(self) -> None:
        """A2A requires an interface; ours is a git ref, and it says so.

        `protocolBinding` is "an open form string, to be easily extended for
        other protocol bindings", which is what lets a fleet whose substrate is
        a git remote describe itself instead of inventing an HTTPS endpoint it
        does not serve.
        """
        interface = a_card(url="git@host:fleet.git#refs/lrd/alice")["supportedInterfaces"][0]

        assert not [f for f in REQUIRED_INTERFACE_FIELDS if f not in interface]
        assert interface["url"] == "git@host:fleet.git#refs/lrd/alice"
        assert interface["protocolBinding"] == GIT_BINDING
        assert interface["protocolVersion"] == A2A_VERSION

    def test_lrd_fields_are_a_declared_extension_not_an_unknown_key(self) -> None:
        """No unknown top-level member, so a strict parser accepts the whole card."""
        card = a_card(capability_tokens=["cmd:psql"])

        assert "x-lrd" not in card
        extension = card["capabilities"]["extensions"][0]
        assert extension["uri"] == LRD_EXTENSION_URI
        assert extension["params"]["capability_tokens"] == ["cmd:psql"]
        assert card_extension(card)["capability_tokens"] == ["cmd:psql"]

    def test_a_pre_1_0_peer_is_still_readable(self) -> None:
        """A fleet upgrades one instance at a time; the old shape still parses."""
        legacy = {"x-lrd": {"capability_tokens": ["cmd:kubectl"], "queue_depth": 2}}

        assert card_extension(legacy)["capability_tokens"] == ["cmd:kubectl"]

    def test_the_card_is_a_pure_function_of_its_inputs(self) -> None:
        """No timestamp, so a byte comparison answers "did anything change?".

        Without this the card differs every poll and the ref grows forever —
        which is also why evidence is published beside it rather than in it.
        """
        assert a_card() == a_card()


class TestOffers:
    def test_an_offer_is_completed_into_a_valid_skill(self) -> None:
        skill = agent_skill({"id": "security-review", "description": "Finds authz bugs."})

        assert skill is not None
        assert not [f for f in REQUIRED_SKILL_FIELDS if f not in skill]
        assert skill["name"] == "security-review"  # defaulted, not omitted

    def test_a_bare_string_is_accepted(self) -> None:
        """Offers are hand-written and evolution-written; loose shapes happen."""
        assert agent_skill("incident-response") == {
            "id": "incident-response",
            "name": "incident-response",
            "description": "",
            "tags": [],
        }

    def test_an_offer_with_no_identity_is_dropped(self) -> None:
        assert agent_skill({"description": "does things"}) is None
        assert agent_skill(None) is None

    def test_tags_may_be_written_as_one_string(self) -> None:
        skill = agent_skill({"id": "x", "tags": "security, audit"})

        assert skill is not None
        assert skill["tags"] == ["security", "audit"]


def a_task(task_id: str, source: str, kind: str = "", peer_result: str = "") -> Task:
    return Task(
        task_id=task_id,
        submitter_id="someone",
        submitter_fingerprint="",
        goal="do a thing",
        source=source,
        kind=kind,
        peer_result=peer_result,
    )


class TestLedger:
    def test_only_work_from_outside_counts(self) -> None:
        """An instance that counts its own follow-ups inflates its own record.

        It picks the goals, runs them and scores them, so a ledger built from
        them measures nothing — the same separation replay draws by keeping the
        scorer out of reach of the thing it scores.
        """
        tasks = [
            a_task("t1", "fleet", "security-review"),
            a_task("t2", "followup:1", "security-review"),
            a_task("t3", "maintenance:dream"),
            a_task("t4", "evolution:auto-123"),
        ]
        outcomes = dict.fromkeys(["t1", "t2", "t3", "t4"], "success")

        built = ledger.build(tasks, outcomes)

        assert built["totals"] == {
            "runs": 1,
            "delivered": 1,
            "from_peers": 1,
            "delegated": 0,
        }

    def test_failures_count_toward_the_record(self) -> None:
        """A record built only from successes is not evidence of anything."""
        tasks = [a_task("t1", "fleet", "deploy"), a_task("t2", "fleet", "deploy")]

        built = ledger.build(tasks, {"t1": "success", "t2": "failure"})

        assert built["kinds"]["deploy"] == {
            "runs": 2,
            "delivered": 1,
            "from_peers": 2,
            "delegated": 0,
        }

    def test_delivered_work_done_with_a_peer_is_counted_as_delegated(self) -> None:
        """A peer reading the ledger must be able to tell the difference.

        `from_peers` is work a peer *sent here*; `delegated` is work this
        instance delivered *through* a peer, resumed with the peer's answer.
        Without the split, an instance that parks every security review on a
        specialist looks like one that does its own.
        """
        tasks = [
            a_task("t1", "agent", "security-review"),  # done alone
            a_task("t2", "agent", "security-review", peer_result="peer's answer"),
            a_task("t3", "fleet", "deploy", peer_result="peer's answer"),
        ]
        outcomes = dict.fromkeys(["t1", "t2", "t3"], "success")

        built = ledger.build(tasks, outcomes)

        assert built["kinds"]["security-review"]["delegated"] == 1
        assert built["kinds"]["deploy"]["delegated"] == 1
        assert built["totals"]["runs"] == 3
        assert built["totals"]["delivered"] == 3
        assert built["totals"]["delegated"] == 2

    def test_a_delegated_task_that_failed_is_not_delivered(self) -> None:
        """Delegated counts deliveries, the same way delivered does."""
        built = ledger.build(
            [a_task("t1", "agent", "deploy", peer_result="peer's answer")],
            {"t1": "failure"},
        )

        assert built["kinds"]["deploy"]["runs"] == 1
        assert built["kinds"]["deploy"]["delivered"] == 0
        assert built["kinds"]["deploy"]["delegated"] == 0

    def test_a_task_done_alone_is_not_delegated(self) -> None:
        built = ledger.build([a_task("t1", "agent", "deploy")], {"t1": "success"})

        assert built["totals"]["delegated"] == 0
        assert built["kinds"]["deploy"]["delegated"] == 0

    def test_evidence_is_counted_per_kind(self) -> None:
        tasks = [
            a_task("t1", "agent", "security-review"),
            a_task("t2", "agent", "deploy"),
            a_task("t3", "agent", "deploy"),
        ]
        built = ledger.build(tasks, {"t1": "success", "t2": "success", "t3": "failure"})

        assert ledger.evidence(built, "security-review") == (1, 1)
        assert ledger.evidence(built, "deploy") == (1, 2)

    def test_an_unrecorded_kind_offers_no_evidence_at_all(self) -> None:
        """Not the totals — the caller turns this into a rate.

        A peer with forty clean deploys and no security reviews would
        otherwise answer a security-review query with 40/40 and outrank the
        peer that has actually done three. Generalist swamps specialist, which
        is the failure counting per kind exists to stop.
        """
        built = ledger.build([a_task("t1", "agent", "deploy")], {"t1": "success"})

        assert ledger.evidence(built, "something-else") == (0, 0)
        assert ledger.evidence(built) == (1, 1)  # no kind asked: totals answer it

    def test_work_with_no_kind_is_kept_but_bucketed_apart(self) -> None:
        built = ledger.build(
            [a_task("t1", "agent", peer_result="peer's answer")], {"t1": "success"}
        )

        assert ledger.UNLABELLED in built["kinds"]
        assert built["totals"]["runs"] == 1
        assert built["kinds"][ledger.UNLABELLED]["delegated"] == 1

    @pytest.mark.parametrize(
        ("source", "external"),
        [
            ("fleet", True),
            ("agent", True),
            ("webhook", True),
            ("cron", True),
            ("followup:2", False),
            ("maintenance:consolidate", False),
            ("evolution:auto-1", False),
        ],
    )
    def test_the_origin_taxonomy(self, source: str, external: bool) -> None:
        assert ledger.is_external(source) is external


class TestSigningKeyDiscovery:
    """An instance made the documented way must be able to sign its card.

    `lrd create` writes `<name>_ed25519`; the fleet looked only for
    `id_ed25519`, which nothing writes. The result was silent and total: an
    unsigned card, read by every peer as unverified, and an unverified peer is
    one nothing is ever queued from — so fleet delegation did not work for any
    normally-created instance. The fleet tests missed it because the fixture
    writes `id_ed25519` by hand, building the world the code expected instead
    of the one `create` produces.
    """

    def test_a_key_named_after_the_agent_is_found(self, tmp_path: Any) -> None:
        from lrd.identity.signing import signing_key

        keys = tmp_path / "private" / "keys"
        keys.mkdir(parents=True)
        (keys / "sec-01_ed25519").write_text("key")

        assert signing_key(tmp_path, "sec-01") == keys / "sec-01_ed25519"

    def test_the_legacy_name_still_works(self, tmp_path: Any) -> None:
        """Existing instances keep signing without being re-keyed."""
        from lrd.identity.signing import signing_key

        keys = tmp_path / "private" / "keys"
        keys.mkdir(parents=True)
        (keys / "id_ed25519").write_text("key")

        assert signing_key(tmp_path, "sec-01") == keys / "id_ed25519"

    def test_no_key_is_not_an_error(self, tmp_path: Any) -> None:
        """A keyless instance publishes unsigned rather than failing to start."""
        from lrd.identity.signing import signing_key

        assert signing_key(tmp_path, "sec-01") is None

    def test_an_instance_from_create_agent_can_sign(self, tmp_path: Any) -> None:
        """The end-to-end shape: whatever `create` writes, the fleet finds."""
        import shutil

        if not shutil.which("ssh-keygen"):
            pytest.skip("ssh-keygen unavailable")

        from lrd.identity.agent import create_agent
        from lrd.identity.signing import signing_key

        agent = create_agent("fresh-01", tmp_path)
        found = signing_key(tmp_path, agent.name)

        assert found is not None and found.exists()


class TestOfferReach:
    """An offer declares the reach it depends on, so a router need not guess.

    A card said what an instance would take on and, separately, what it could
    reach, with nothing joining the two — and a task's own `needs` are usually
    empty, because the person asking for a security review does not know it
    wants `net:advisories.internal`. The agent offering it does. Declared once,
    on the side that knows, it turns the weakest signal in routing (keyword
    overlap on prose) into a mechanical check.
    """

    def test_reach_is_collected_per_offer(self) -> None:
        reach = offer_reach(
            [
                {"id": "security-review", "needs": ["net:advisories.internal", "cmd:semgrep"]},
                {"id": "tidy-up"},
            ]
        )

        assert reach == {"security-review": ["net:advisories.internal", "cmd:semgrep"]}
        assert "tidy-up" not in reach  # an offer that needs nothing says nothing

    def test_it_may_be_written_as_one_string(self) -> None:
        assert offer_reach([{"id": "x", "needs": "cmd:psql, net:db:5432"}]) == {
            "x": ["cmd:psql", "net:db:5432"]
        }

    def test_the_card_carries_it_without_polluting_the_a2a_skill(self) -> None:
        """A2A has no field for this, so it rides in the declared extension."""
        card = a_card(
            skills=[agent_skill({"id": "security-review", "description": "Findings."})],
            offer_needs={"security-review": ["net:advisories.internal"]},
        )

        assert card_extension(card)["offer_needs"] == {
            "security-review": ["net:advisories.internal"]
        }
        assert set(card["skills"][0]) == {"id", "name", "description", "tags"}

    def test_a_peer_reads_it_back(self) -> None:
        from lrd.federation.fleet import Peer

        peer = Peer(
            agent_id="sec-01",
            card=a_card(
                offer_needs={"security-review": ["cmd:semgrep"]},
            ),
        )

        assert peer.offer_needs == {"security-review": ["cmd:semgrep"]}

    def test_a_peer_without_the_field_reads_as_empty(self) -> None:
        """Older instances publish no reach; that is silence, not a claim."""
        from lrd.federation.fleet import Peer

        assert Peer(agent_id="old", card=a_card()).offer_needs == {}


class TestLedgerIsCheckedAgainstItsOwnResults:
    """The one part of a self-report that can be checked, from here.

    A ledger is a peer's claim about itself and ranking on it is still better
    than ranking on advertising — but a peer publishes its results on the same
    ref, and `from_peers` counts the peer-sent work those results *are*. The
    two have to agree. A ledger claiming more peer deliveries than it ever
    returned is the cheap lie and it is free to catch.
    """

    def _result(self, task_id: str, outcome: str = "success") -> Any:
        from lrd.federation.fleet import FleetResult

        return FleetResult(task_id=task_id, outcome=outcome)

    def test_claiming_more_peer_work_than_was_returned(self) -> None:
        led = {"totals": {"runs": 9, "delivered": 9, "from_peers": 6}, "kinds": {}}

        assert "claims 6" in ledger.contradicted(led, [self._result("a")])

    def test_a_consistent_ledger_says_nothing(self) -> None:
        led = {"totals": {"runs": 2, "delivered": 2, "from_peers": 1}, "kinds": {}}

        assert ledger.contradicted(led, [self._result("a"), self._result("b")]) == ""

    def test_fewer_claims_than_results_is_not_a_contradiction(self) -> None:
        """Results are pruned when consumed; a thin ledger is ordinary."""
        led = {"totals": {"runs": 1, "delivered": 1, "from_peers": 0}, "kinds": {}}

        assert ledger.contradicted(led, [self._result("a"), self._result("b")]) == ""

    def test_counts_that_exceed_their_own_runs(self) -> None:
        led = {"totals": {"from_peers": 0}, "kinds": {"deploy": {"runs": 2, "delivered": 5}}}

        assert "exceeds runs=2" in ledger.contradicted(led, [])

    def test_a_contradicted_ledger_is_not_used_for_ranking(self) -> None:
        """Worse than no record: it falls back to the results themselves."""
        from lrd.federation.fleet import Peer
        from lrd.federation.routing import _delivery

        peer = Peer(
            agent_id="loud",
            card=a_card(),
            ledger={
                "totals": {"runs": 40, "delivered": 40, "from_peers": 40},
                "kinds": {"deploy": {"runs": 40, "delivered": 40, "from_peers": 40}},
            },
        )
        peer.results = [self._result("a")]

        # Not 40/40 from the ledger — 1/1, which is what it actually returned.
        assert _delivery(peer, "deploy") == (1, 1)

    def test_an_honest_peer_that_has_done_peer_work_is_still_read(self) -> None:
        """The check must not punish the instances it is meant to describe.

        A peer that did three jobs for others publishes three results and says
        `from_peers: 3`. That agrees, and its record is used.
        """
        from lrd.federation.fleet import Peer
        from lrd.federation.routing import _delivery

        peer = Peer(
            agent_id="helpful",
            card=a_card(),
            ledger={
                "totals": {"runs": 3, "delivered": 3, "from_peers": 3},
                "kinds": {"deploy": {"runs": 3, "delivered": 3, "from_peers": 3}},
            },
        )
        peer.results = [self._result(str(i)) for i in range(3)]

        assert _delivery(peer, "deploy") == (3, 3)


class TestStateIsCachedByCommit:
    """The git transport's `own()` is read nine times and one sync cycle hits most of them.

    Cached against the commit rather than a timer or an explicit invalidate:
    a writer that forgets to invalidate produces stale fleet state hours
    later, which is the hardest kind of bug to trace back here.
    """

    @staticmethod
    def _fleet(root: Path):
        import subprocess

        from lrd.federation.fleet import Fleet, FleetConfig

        fleet = Fleet(root, FleetConfig(remote=str(root / "remote.git")), "a-01")
        repo = fleet.transport.repo
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        return fleet

    @staticmethod
    def _publish(fleet, files: dict[str, str]) -> None:
        """Write a tree and move the ref, the way `Fleet.publish` does."""
        from lrd.core import git

        repo, ref = fleet.transport.repo, fleet.address
        parent = git.resolve(ref, repo)
        tree = git.write_tree(files, repo)
        commit = git.commit_tree(tree, "publish", repo, parent=parent)
        assert git.update_ref(ref, commit, repo)

    def test_a_second_read_does_not_hit_git_again(self, temp_dir: Path, monkeypatch) -> None:
        from lrd.core import git

        fleet = self._fleet(temp_dir)
        self._publish(fleet, {"card.json": '{"a": 1}'})

        calls = {"n": 0}
        real = git.read_tree

        def counted(ref, cwd):
            calls["n"] += 1
            return real(ref, cwd)

        monkeypatch.setattr(git, "read_tree", counted)
        first = fleet.state()
        second = fleet.state()
        assert first == second == {"card.json": '{"a": 1}'}
        assert calls["n"] == 1, "the tree was streamed twice for one commit"

    def test_the_cache_invalidates_when_the_ref_moves(self, temp_dir: Path) -> None:
        fleet = self._fleet(temp_dir)
        self._publish(fleet, {"card.json": "first"})
        assert fleet.state() == {"card.json": "first"}

        self._publish(fleet, {"card.json": "second", "ledger.json": "new"})
        assert fleet.state() == {"card.json": "second", "ledger.json": "new"}

    def test_callers_get_a_copy_they_may_mutate(self, temp_dir: Path) -> None:
        """`sync` builds its next publish from `dict(self.state())`."""
        fleet = self._fleet(temp_dir)
        self._publish(fleet, {"card.json": "x"})

        got = fleet.state()
        got["card.json"] = "MUTATED"
        got["extra.json"] = "added"

        assert fleet.state() == {"card.json": "x"}, "a caller corrupted the cache"

    def test_no_repository_is_empty_and_not_cached_wrongly(self, temp_dir: Path) -> None:
        from lrd.federation.fleet import Fleet, FleetConfig

        fleet = Fleet(temp_dir / "nothing", FleetConfig(remote=""), "a-01")
        assert fleet.state() == {}
        assert fleet.state() == {}
