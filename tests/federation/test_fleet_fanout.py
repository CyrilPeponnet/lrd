"""Fan-out over the fleet: joins, deadlines, meta, depth, the import hook, idle refresh.

Every test runs over each transport (the `remote` fixture of `test_fleet.py`).
Instances are real: their own board, key, card and connector, syncing for real.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lrd.federation.bbs import TaskState, TrustLevel
from lrd.federation.connectors import fleet as connector_module
from lrd.federation.fleet import (
    EXPIRED,
    FleetMessage,
    check_meta,
    deadline_in,
    parse_duration,
    past_deadline,
)
from lrd.federation.queue import Task
from tests.federation.test_fleet import Instance, make_instance, remote  # noqa: F401


@pytest.fixture
def fleet4(tmp_path: Path, remote: str) -> dict[str, Instance]:  # noqa: F811
    """A coordinator and three peers, each owning one cluster token."""
    names = ("coord", "bob", "carol", "dave")
    nodes = {name: make_instance(tmp_path, remote, name) for name in names}
    for name, node in nodes.items():
        # carol declares nothing, so work pinned to `cluster:carol` is declined there
        node.publish_card(tokens=[] if name in ("coord", "carol") else [f"cluster:{name}"])
    for peer in ("bob", "carol", "dave"):
        nodes["coord"].trust(nodes[peer], TrustLevel.DELEGATED)
        nodes[peer].trust(nodes["coord"], TrustLevel.DELEGATED)
    return nodes


def running_task(node: Instance, goal: str = "Check the load on every cluster") -> Task:
    published = node.bbs.publish_task(
        goal=goal, submitter_id="person:cyril", submitter_fingerprint=node.fingerprint
    )
    task = published.value
    assert task is not None
    node.bbs.approve_task(task.task_id, approved_by="human")
    assert node.bbs.claim_task(task.task_id).success
    return task


def fan_out(node: Instance, task: Task, peers: list[str], deadline: str = "") -> list[str]:
    """One `ask` per peer, pinned to that peer's cluster, then park: what a coordinator does."""
    ids = []
    for n, peer in enumerate(peers, start=1):
        message_id = task.task_id if n == 1 else f"{task.task_id}~{n}"
        sent = node.fleet.send(
            FleetMessage(
                task_id=message_id,
                on_task=task.task_id if n > 1 else "",
                to=peer,
                goal=f"Load on cluster {peer}?",
                intent="ask",
                needs=[f"cluster:{peer}"],
                deadline=deadline,
                from_id=node.name,
                from_fingerprint=node.fingerprint,
            )
        )
        assert sent.success, sent.error
        ids.append(message_id)
    assert node.bbs.park_for_peer(task.task_id).success
    return ids


def finish_imported(node: Instance, summary: str) -> None:
    """Run what the peer imported: complete it, then sync so the result is published."""
    (imported,) = node.bbs.get_approved_tasks()
    assert node.bbs.claim_task(imported.task_id).success
    assert node.bbs.complete_task(imported.task_id, outcome="success", summary=summary).success
    node.connector.sync()


@pytest.fixture
def after_deadline(monkeypatch: pytest.MonkeyPatch):
    """Move the connector's clock past every deadline set in a test."""

    def later() -> None:
        future = datetime.now(UTC) + timedelta(hours=1)
        monkeypatch.setattr(
            connector_module, "past_deadline", lambda d, now=None: past_deadline(d, future)
        )

    return later


class TestAFanOutIsJoined:
    def test_three_peers_one_answers_one_declines_one_is_silent(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        coord, bob, carol, dave = (fleet4[n] for n in ("coord", "bob", "carol", "dave"))
        task = running_task(coord)
        ids = fan_out(coord, task, ["bob", "carol", "dave"], deadline=deadline_in("10m"))

        assert bob.connector.sync()["imported"] == 1
        assert carol.connector.sync()["declined"] == 1
        assert dave.connector.sync()["imported"] == 1
        finish_imported(bob, "bob: load 0.42")

        # Two of three resolved: nothing resumes yet
        assert coord.connector.sync()["closed"] == 0
        held = coord.bbs.get_task(task.task_id).value
        assert held.state is TaskState.AWAITING_PEER
        assert {held.answers[i]["status"] for i in ids[:2]} == {"answered", "declined"}

        after_deadline()
        report = coord.connector.sync()
        assert report["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED
        assert set(back.exchanges) == set(ids)
        assert "bob: load 0.42" in back.context
        assert "no answer from carol (declined: missing cluster:carol)" in back.context
        assert "no answer from dave (timeout: deadline" in back.context
        assert coord.fleet.outbox() == []

        # Nothing resumes a second time
        assert coord.connector.sync()["closed"] == 0

    def test_a_late_answer_is_recorded_and_resumes_nothing(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        coord, dave = fleet4["coord"], fleet4["dave"]
        task = running_task(coord)
        (only,) = fan_out(coord, task, ["dave"], deadline=deadline_in("10m"))
        dave.connector.sync()
        after_deadline()
        assert coord.connector.sync()["closed"] == 1
        assert f"{EXPIRED}/{only}.json" in coord.fleet.state()
        resumed = coord.bbs.get_task(task.task_id).value
        assert coord.bbs.claim_task(task.task_id).success  # the resumed run starts

        finish_imported(dave, "dave: load 0.9, sorry I was slow")
        report = coord.connector.sync()
        assert report["late"] == 1 and report["closed"] == 0

        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.RUNNING  # not re-queued under the run
        assert back.exchanges == resumed.exchanges
        assert back.answers[only]["late"]["text"] == "dave: load 0.9, sorry I was slow"
        assert f"{EXPIRED}/{only}.json" not in coord.fleet.state()
        assert coord.connector.sync()["late"] == 0

    def test_every_answer_in_means_no_wait_for_the_deadline(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob, dave = fleet4["coord"], fleet4["bob"], fleet4["dave"]
        task = running_task(coord)
        fan_out(coord, task, ["bob", "dave"], deadline=deadline_in("1h"))
        for peer, load in ((bob, "0.1"), (dave, "0.2")):
            peer.connector.sync()
            finish_imported(peer, f"{peer.name}: {load}")

        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED
        assert "bob: 0.1" in back.context and "dave: 0.2" in back.context

    def test_a_failed_peer_counts_as_answered_with_its_status(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        fan_out(coord, task, ["bob"])
        bob.connector.sync()
        (imported,) = bob.bbs.get_approved_tasks()
        bob.bbs.claim_task(imported.task_id)
        bob.bbs.complete_task(imported.task_id, outcome="failure", summary="kubectl timed out")
        bob.connector.sync()

        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert "no answer from bob (failed: failure: kubectl timed out)" in back.context
        # A failure is an answer: nothing waits for it to come late
        assert not any(k.startswith(f"{EXPIRED}/") for k in coord.fleet.state())
        assert coord.connector.sync()["late"] == 0

    def test_answers_that_arrive_before_the_task_parks_wait_for_it(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="load?", intent="ask")
        ).success
        bob.connector.sync()
        finish_imported(bob, "bob: 0.3")

        assert coord.connector.sync()["closed"] == 0  # still running: recorded, not resumed
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.RUNNING
        coord.bbs.park_for_peer(task.task_id)
        assert coord.connector.sync()["closed"] == 1
        assert "bob: 0.3" in coord.bbs.get_task(task.task_id).value.context

    def test_a_single_ask_reads_as_it_always_did(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        fan_out(coord, task, ["bob"])
        bob.connector.sync()
        finish_imported(bob, "bob: 0.5")
        coord.connector.sync()
        context = coord.bbs.get_task(task.task_id).value.context
        assert "A peer answered the part this instance could not do" in context


class TestDeadlines:
    def test_a_pinned_delegate_resolves_as_no_answer(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        """Delegated work no other peer can take ends at its deadline, not never."""
        coord, dave = fleet4["coord"], fleet4["dave"]
        task = running_task(coord, "Restart the ingester on dave")
        assert coord.fleet.send(
            FleetMessage(
                task_id=task.task_id,
                to="dave",
                goal="Restart the ingester",
                needs=["cluster:dave"],
                deadline=deadline_in("5m"),
            )
        ).success
        coord.bbs.park_for_peer(task.task_id)
        dave.connector.sync()
        assert coord.connector.sync()["closed"] == 0

        after_deadline()
        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.FAILED
        assert "no answer from dave (timeout" in back.headline + str(
            coord.bbs.get_result(f"result-{task.task_id}").value.summary
        )

    def test_a_declined_delegate_with_nowhere_else_to_go_ends(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, carol = fleet4["coord"], fleet4["carol"]
        task = running_task(coord, "Scale carol")
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="carol", goal="Scale", needs=["cluster:carol"])
        ).success
        coord.bbs.park_for_peer(task.task_id)
        carol.connector.sync()
        assert coord.connector.sync()["closed"] == 1
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.FAILED

    def test_work_past_its_deadline_is_not_imported(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        stale = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="too late", deadline=stale)
        ).success
        report = bob.connector.sync()
        assert report["imported"] == 0 and report["declined"] == 1
        assert bob.bbs.get_all_tasks() == []

    def test_durations(self) -> None:
        assert parse_duration("300") == 300
        assert parse_duration("90s") == 90
        assert parse_duration("5m") == 300
        assert parse_duration("2h") == 7200
        for bad in ("", "soon", "-5m", "0"):
            with pytest.raises(ValueError):
                parse_duration(bad)
        assert deadline_in("") == ""
        assert not past_deadline("") and not past_deadline("not a time")


class TestMeta:
    def test_meta_reaches_the_peers_task_verbatim(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        meta = {"surface": "teams", "thread": "19:abc@thread.v2", "requested_by": "cyril"}
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="load?", meta=meta)
        ).success
        bob.connector.sync()
        (imported,) = bob.bbs.get_all_tasks()
        assert imported.meta == meta
        assert bob.bbs.get_task(imported.task_id).value.meta == meta

    def test_oversized_meta_is_refused_at_send(self, fleet4: dict[str, Instance]) -> None:
        coord = fleet4["coord"]
        sent = coord.fleet.send(
            FleetMessage(task_id="m1", to="bob", goal="x", meta={"k": "v" * 600})
        )
        assert not sent.success and "over 512" in (sent.error or "")

    def test_bad_meta_from_a_peer_is_declined(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        bogus = FleetMessage(task_id="m1", to="bob", goal="x")
        bogus.meta = {"k": 1}  # type: ignore[dict-item]
        assert coord.fleet.publish(outbox=[bogus]).success  # around `send`'s checks
        assert bob.connector.sync()["declined"] == 1
        assert bob.bbs.get_all_tasks() == []

    def test_limits(self) -> None:
        assert check_meta({}) == "" and check_meta({"a": "b"}) == ""
        assert check_meta({f"k{i}": "v" for i in range(17)})
        assert check_meta({"": "v"}) and check_meta("x")


class TestDepth:
    def test_imported_work_cannot_be_sent_on(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        assert coord.fleet.send(FleetMessage(task_id=task.task_id, to="bob", goal="x")).success
        bob.connector.sync()
        (imported,) = bob.bbs.get_all_tasks()
        assert imported.depth == 1

        onward = bob.fleet.send(
            FleetMessage(task_id=imported.task_id, to="dave", goal="you do it"),
            origin_depth=imported.depth,
        )
        assert not onward.success and "max_depth 1" in (onward.error or "")

    def test_a_raised_cap_allows_one_more_hop(self, fleet4: dict[str, Instance]) -> None:
        bob = fleet4["bob"]
        bob.fleet.config.max_depth = 2
        assert bob.fleet.send(
            FleetMessage(task_id="t", to="dave", goal="x"), origin_depth=1
        ).success
        assert bob.fleet.outbox()[0].depth == 2

    def test_a_recipient_refuses_work_deeper_than_its_cap(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        deep = FleetMessage(task_id="deep-1", to="bob", goal="x", depth=3)
        assert coord.fleet.publish(outbox=[deep]).success  # a sender with a higher cap
        assert bob.connector.sync()["declined"] == 1
        refusals = {
            json.loads(v)["reason"]
            for k, v in bob.fleet.state().items()
            if k.startswith("declined/")
        }
        assert refusals == {"delegation depth 3 is over this instance's max_depth 1"}

    def test_a_malformed_depth_reads_as_too_deep(self) -> None:
        assert (
            FleetMessage.from_dict({"task_id": "t", "to": "b", "goal": "g", "depth": "x"}).depth
            > 10
        )


def write_hook(tmp_path: Path, body: str) -> str:
    script = tmp_path / "hook.py"
    script.write_text("import json, sys\nmsg = json.load(sys.stdin)\n" + body)
    return f"{sys.executable} {script}"


class TestTheImportHook:
    def test_a_hook_rewrites_goal_context_and_executor(
        self, tmp_path: Path, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        bob.connector.config.import_hook = write_hook(
            tmp_path,
            "m = msg['message']\n"
            "print(json.dumps({'goal': 'Playbook: ' + m['goal'],"
            " 'context': 'from ' + msg['from'] + ' via ' + m['meta']['surface'],"
            " 'executor': 'pi-fast'}))\n",
        )
        task = running_task(coord)
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="load?", meta={"surface": "teams"})
        ).success
        assert bob.connector.sync()["imported"] == 1
        (imported,) = bob.bbs.get_all_tasks()
        assert imported.goal == "Playbook: load?"
        assert imported.context == "from coord via teams"
        assert imported.executor == "pi-fast"
        assert imported.meta == {"surface": "teams"}

    def test_a_hook_refusal_is_a_decline_with_its_reason(
        self, tmp_path: Path, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        bob.connector.config.import_hook = write_hook(
            tmp_path, "print(json.dumps({'action': 'refuse', 'reason': 'no playbook for this'}))\n"
        )
        task = running_task(coord)
        fan_out(coord, task, ["bob"])
        assert bob.connector.sync()["declined"] == 1
        assert bob.bbs.get_all_tasks() == []
        coord.connector.sync()
        back = coord.bbs.get_task(task.task_id).value
        assert "no answer from bob (declined: no playbook for this)" in back.context

    def test_a_broken_hook_refuses_nothing_and_is_retried(
        self, tmp_path: Path, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        bob.connector.config.import_hook = write_hook(tmp_path, "sys.exit(3)\n")
        task = running_task(coord)
        assert coord.fleet.send(FleetMessage(task_id=task.task_id, to="bob", goal="x")).success

        report = bob.connector.sync()
        assert report["imported"] == 0 and report["declined"] == 0
        assert any("import_hook exited 3" in e for e in report["errors"])
        assert not any(k.startswith("declined/") for k in bob.fleet.state())

        bob.connector.config.import_hook = write_hook(tmp_path, "")
        assert bob.connector.sync()["imported"] == 1

    def test_trust_is_checked_before_the_hook(
        self, tmp_path: Path, remote: str, fleet4: dict[str, Instance]  # noqa: F811
    ) -> None:
        bob = fleet4["bob"]
        stranger = make_instance(tmp_path, remote, "stranger")
        stranger.publish_card()
        marker = tmp_path / "hook-ran"
        bob.connector.config.import_hook = write_hook(
            tmp_path, f"open({str(marker)!r}, 'w').write('ran')\n"
        )
        assert stranger.fleet.send(FleetMessage(task_id="s1", to="bob", goal="x")).success
        assert bob.connector.sync()["untrusted"] == 1
        assert not marker.exists()

    def test_hook_output_is_checked(self) -> None:
        from lrd.federation.import_hook import parse_verdict

        assert parse_verdict("").action == "accept"
        assert parse_verdict('{"action": "refuse"}').reason == "refused by the import hook"
        for bad in ("not json", "[1]", '{"action": "maybe"}', '{"goal": ""}', '{"priority": "x"}'):
            assert parse_verdict(bad).action == "error", bad


class TestIdleRefresh:
    def test_an_unchanged_fleet_is_not_fetched(
        self, fleet4: dict[str, Instance], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lrd.core import git
        from lrd.federation.transport import GitTransport

        coord, bob = fleet4["coord"], fleet4["bob"]
        if not isinstance(coord.fleet.transport, GitTransport):
            pytest.skip("about the git transport itself")
        assert coord.fleet.fetch().success
        fetches: list[str] = []
        real = git.fetch

        def counted(*args, **kwargs):
            fetches.append(args[1])
            return real(*args, **kwargs)

        monkeypatch.setattr(git, "fetch", counted)
        for _ in range(3):
            assert coord.fleet.fetch().success
        assert fetches == []

        assert bob.fleet.publish(extra={"note.txt": "moved"}).success
        peers = coord.fleet.fetch().value or []
        assert len(fetches) == 1
        assert next(p for p in peers if p.agent_id == "bob").verified
