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


class TestEdges:
    def test_a_failed_publish_after_a_join_does_not_re_park_the_task(
        self, fleet4: dict[str, Instance], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lrd.core.result import Result
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        (only,) = fan_out(coord, task, ["bob"])
        bob.connector.sync()
        finish_imported(bob, "bob: 0.7")

        real = coord.fleet.publish
        monkeypatch.setattr(coord.fleet, "publish", lambda **kw: Result.fail("push rejected"))
        report = coord.connector.sync()
        assert report["closed"] == 1 and "push rejected" in report["errors"]
        assert [m.task_id for m in coord.fleet.outbox()] == [only]  # the drop did not land

        daemon = AgentDaemon(coord.data_path, DaemonConfig())
        daemon._fleet, daemon._bbs = coord.fleet, coord.bbs
        assert coord.bbs.claim_task(task.task_id).success  # the resumed run
        assert daemon._handed_to_peer(task.task_id) is False  # its ask was answered already

        monkeypatch.setattr(coord.fleet, "publish", real)
        coord.connector.sync()
        assert coord.fleet.outbox() == []

    def test_a_low_or_unreadable_depth_cannot_get_under_the_cap(self) -> None:
        def depth(value: object) -> int:
            return FleetMessage.from_dict(
                {"task_id": "t", "to": "b", "goal": "g", "depth": value}
            ).depth

        assert depth(0) == 1 and depth(-5) == 1
        assert depth(float("inf")) > 10 and depth(None) > 10

    def test_a_bad_file_in_a_peers_outbox_skips_only_that_file(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        assert coord.fleet.send(FleetMessage(task_id="good-1", to="bob", goal="x")).success
        assert coord.fleet.publish(
            outbox=coord.fleet.outbox(),
            extra={
                "outbox/list.json": "[1, 2]",
                "outbox/inf.json": '{"task_id": "inf-1", "to": "bob", "goal": "g", "depth": Infinity}',
            },
        ).success
        report = bob.connector.sync()
        assert report["imported"] == 1, report
        assert [t.goal for t in bob.bbs.get_all_tasks()] == ["x"]

    def test_a_delegate_past_its_deadline_waits_for_its_run_to_park(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        coord, dave = fleet4["coord"], fleet4["dave"]
        task = running_task(coord, "Restart the ingester on dave")
        assert coord.fleet.send(
            FleetMessage(
                task_id=task.task_id, to="dave", goal="Restart", deadline=deadline_in("5m")
            )
        ).success
        dave.connector.sync()
        after_deadline()
        assert coord.connector.sync()["closed"] == 0
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.RUNNING

        coord.bbs.park_for_peer(task.task_id)
        assert coord.connector.sync()["closed"] == 1
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.FAILED

    def test_an_answer_before_the_join_beats_a_recorded_timeout(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        assert coord.fleet.send(
            FleetMessage(
                task_id=task.task_id,
                to="bob",
                goal="load?",
                intent="ask",
                deadline=deadline_in("5m"),
            )
        ).success
        bob.connector.sync()
        after_deadline()
        coord.connector.sync()  # still running: the timeout is held, nothing joins
        assert coord.bbs.get_task(task.task_id).value.answers[task.task_id]["status"] == "timeout"

        finish_imported(bob, "bob: 0.4")
        coord.connector.sync()
        assert coord.bbs.get_task(task.task_id).value.answers[task.task_id]["status"] == "answered"
        coord.bbs.park_for_peer(task.task_id)
        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert "bob: 0.4" in back.context and "timeout" not in back.context
        assert not any(k.startswith(f"{EXPIRED}/") for k in coord.fleet.state())

    def test_asks_of_a_finished_task_are_dropped(self, fleet4: dict[str, Instance]) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        assert coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="load?", intent="ask")
        ).success
        bob.connector.sync()
        assert coord.bbs.complete_task(task.task_id, outcome="success", summary="did it").success
        coord.connector.sync()
        assert coord.fleet.outbox() == []  # nobody is left to read the answer

    def test_an_ask_with_no_task_stays_until_it_is_answered(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        assert coord.fleet.send(
            FleetMessage(task_id="coord-1234", to="bob", goal="load?", intent="ask")
        ).success
        coord.connector.sync()
        assert [m.task_id for m in coord.fleet.outbox()] == ["coord-1234"]
        assert bob.connector.sync()["imported"] == 1
        finish_imported(bob, "bob: 0.1")
        coord.connector.sync()
        assert coord.fleet.outbox() == []
        assert coord.fleet.answer_for("coord-1234").summary == "bob: 0.1"

    def test_a_refusing_hook_is_asked_once(
        self, tmp_path: Path, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        calls = tmp_path / "calls"
        bob.connector.config.import_hook = write_hook(
            tmp_path,
            f"open({str(calls)!r}, 'a').write('x')\n"
            "print(json.dumps({'action': 'refuse', 'reason': 'no'}))\n",
        )
        assert coord.fleet.send(FleetMessage(task_id="r1", to="bob", goal="x")).success
        for _ in range(3):
            bob.connector.sync()
        assert calls.read_text() == "x"

    def test_a_hook_that_hangs_is_killed_with_what_it_started(self, tmp_path: Path) -> None:
        import time

        from lrd.federation.import_hook import run_hook

        script = tmp_path / "slow.sh"
        script.write_text("#!/bin/sh\nsleep 30 &\nsleep 30\n")
        script.chmod(0o755)
        started = time.monotonic()
        verdict = run_hook(str(script), {}, timeout=0.5)
        assert verdict.action == "error" and "timed out" in verdict.reason
        assert time.monotonic() - started < 5

    def test_hook_errors_are_said_once_in_daemon_mode(self, capsys) -> None:
        from lrd.federation.connectors.fleet import FleetConnector

        announced: set[str] = set()
        report = {"errors": ["m1: import_hook exited 3: boom"]}
        FleetConnector._announce(report, announced)
        FleetConnector._announce(report, announced)
        out = capsys.readouterr()
        assert (out.out + out.err).count("import_hook exited 3") == 1


class TestPeopleAndPeersTogether:
    """A task that asks a person and a peer resumes once, with both answers."""

    @staticmethod
    def asks_both(coord: Instance) -> tuple[Task, str]:
        from lrd.federation import people

        people.put(coord.data_path, people.Person(person_id="cyril", role="operator"))
        assert people.link(
            coord.data_path, people.issue_code(coord.data_path, "cli:local"), "cyril"
        ).success
        task = running_task(coord, "Is it safe to deploy tonight?")
        assert coord.bbs.ask(task.task_id, "q-freeze", "Any freeze this week?", []).success
        (only,) = fan_out(coord, task, ["bob"])
        assert coord.bbs.note_sent(task.task_id, only, "ask").success  # what the daemon's send does
        return task, only

    def test_the_person_first_waits_for_the_peer(self, fleet4: dict[str, Instance]) -> None:
        from lrd.federation import commands

        coord, bob = fleet4["coord"], fleet4["bob"]
        task, _ = self.asks_both(coord)
        said = commands.answer(coord.bbs, "cli:local", "q-freeze", "no freeze")
        assert said.success and "when the rest is in" in str(said.value)
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.AWAITING_PEER

        bob.connector.sync()
        finish_imported(bob, "bob: load 0.3")
        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED
        assert "no freeze" in back.context and "bob: load 0.3" in back.context

    def test_the_peer_first_waits_for_the_person(self, fleet4: dict[str, Instance]) -> None:
        from lrd.federation import commands

        coord, bob = fleet4["coord"], fleet4["bob"]
        task, _ = self.asks_both(coord)
        bob.connector.sync()
        finish_imported(bob, "bob: load 0.3")
        assert coord.connector.sync()["closed"] == 0
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.AWAITING_PEER

        said = commands.answer(coord.bbs, "cli:local", "q-freeze", "no freeze")
        assert said.success and str(said.value).endswith("resumes")
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED
        assert "no freeze" in back.context and "bob: load 0.3" in back.context
        assert "You asked 2 questions" in back.context

        assert coord.connector.sync()["closed"] == 0  # nothing resumes twice
        assert coord.fleet.outbox() == []

    def test_an_unregistered_ask_is_found_by_the_connector(
        self, fleet4: dict[str, Instance]
    ) -> None:
        """A send that skipped `note_sent` is still waited for after one sync."""
        from lrd.federation import commands, people

        coord = fleet4["coord"]
        people.put(coord.data_path, people.Person(person_id="cyril", role="operator"))
        people.link(coord.data_path, people.issue_code(coord.data_path, "cli:local"), "cyril")
        task = running_task(coord)
        coord.bbs.ask(task.task_id, "q1", "ok?", [])
        fan_out(coord, task, ["bob"])
        coord.connector.sync()
        commands.answer(coord.bbs, "cli:local", "q1", "yes")
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.AWAITING_PEER


class TestDelegatesSettleToo:
    """A `delegate` hands the whole job over: it joins with everything else open."""

    @staticmethod
    def delegate(coord: Instance, task: Task, peer: str, n: int = 1) -> str:
        message_id = task.task_id if n == 1 else f"{task.task_id}~{n}"
        assert coord.fleet.send(
            FleetMessage(
                task_id=message_id,
                on_task=task.task_id if n > 1 else "",
                to=peer,
                goal=f"Restart the ingester on {peer}",
                needs=[f"cluster:{peer}"],
            )
        ).success
        coord.bbs.note_sent(task.task_id, message_id, "delegate")
        return message_id

    def test_a_delegate_answered_mid_run_waits_for_the_run_to_park(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord, "Restart the ingester")
        self.delegate(coord, task, "bob")
        bob.connector.sync()
        finish_imported(bob, "restarted on bob")

        assert coord.connector.sync()["closed"] == 0
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.RUNNING
        coord.bbs.park_for_peer(task.task_id)
        assert coord.connector.sync()["closed"] == 1
        done = coord.bbs.get_task(task.task_id).value
        assert done.state is TaskState.COMPLETED
        result = coord.bbs.get_result(f"result-{task.task_id}").value
        assert result.summary == "restarted on bob" and result.executor == "fleet:bob"

    def test_two_delegates_complete_once_with_both(self, fleet4: dict[str, Instance]) -> None:
        coord, bob, dave = fleet4["coord"], fleet4["bob"], fleet4["dave"]
        task = running_task(coord, "Restart the ingester everywhere")
        self.delegate(coord, task, "bob")
        self.delegate(coord, task, "dave", n=2)
        coord.bbs.park_for_peer(task.task_id)
        bob.connector.sync()
        dave.connector.sync()
        finish_imported(bob, "restarted on bob")
        assert coord.connector.sync()["closed"] == 0  # dave still owes its part

        finish_imported(dave, "restarted on dave")
        assert coord.connector.sync()["closed"] == 1
        result = coord.bbs.get_result(f"result-{task.task_id}").value
        assert result.outcome == "success" and result.executor == "fleet:bob,dave"
        assert "restarted on bob" in result.summary and "restarted on dave" in result.summary
        assert coord.connector.sync()["closed"] == 0 and coord.fleet.outbox() == []

    def test_one_failed_delegate_fails_a_task_with_no_gate(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob, carol = fleet4["coord"], fleet4["bob"], fleet4["carol"]
        task = running_task(coord, "Restart the ingester everywhere")
        self.delegate(coord, task, "bob")
        self.delegate(coord, task, "carol", n=2)  # carol lacks cluster:carol: declines
        coord.bbs.park_for_peer(task.task_id)
        bob.connector.sync()
        carol.connector.sync()
        finish_imported(bob, "restarted on bob")

        assert coord.connector.sync()["closed"] == 1
        assert coord.bbs.get_task(task.task_id).value.state is TaskState.FAILED
        summary = coord.bbs.get_result(f"result-{task.task_id}").value.summary
        assert "restarted on bob" in summary and "no answer from carol (declined" in summary

    def test_a_gated_delegate_resumes_on_a_delivery_and_fails_without_one(
        self, fleet4: dict[str, Instance]
    ) -> None:
        coord, bob, carol = fleet4["coord"], fleet4["bob"], fleet4["carol"]
        for peer, state in ((bob, TaskState.APPROVED), (carol, TaskState.FAILED)):
            published = coord.bbs.publish_task(
                goal=f"Restart on {peer.name}",
                submitter_id="person:cyril",
                submitter_fingerprint=coord.fingerprint,
                verifier="test -f restarted",
            )
            task = published.value
            coord.bbs.approve_task(task.task_id, approved_by="human")
            coord.bbs.claim_task(task.task_id)
            self.delegate(coord, task, peer.name)
            coord.bbs.park_for_peer(task.task_id)
            if peer.connector.sync()["imported"]:
                finish_imported(peer, "restarted")
            coord.connector.sync()
            assert coord.bbs.get_task(task.task_id).value.state is state, peer.name

    def test_a_delegate_and_a_person_wait_for_each_other(self, fleet4: dict[str, Instance]) -> None:
        """Something left to do here (the person's answer): it resumes, it does not complete."""
        from lrd.federation import commands

        coord, bob = fleet4["coord"], fleet4["bob"]
        from lrd.federation import people

        people.put(coord.data_path, people.Person(person_id="cyril", role="operator"))
        people.link(coord.data_path, people.issue_code(coord.data_path, "cli:local"), "cyril")
        task = running_task(coord, "Restart the ingester if there is no freeze")
        coord.bbs.ask(task.task_id, "q-freeze", "Any freeze this week?", [])
        self.delegate(coord, task, "bob", n=2)
        coord.bbs.park_for_peer(task.task_id)
        bob.connector.sync()
        finish_imported(bob, "restarted on bob")
        assert coord.connector.sync()["closed"] == 0

        assert commands.answer(coord.bbs, "cli:local", "q-freeze", "no freeze").success
        back = coord.bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED
        assert "no freeze" in back.context and "restarted on bob" in back.context


class TestFromTheLiveRun:
    """Three defects a live three-instance run found."""

    def test_a_send_from_a_stale_view_does_not_replace_the_first(
        self, tmp_path: Path, remote: str, fleet4: dict[str, Instance]  # noqa: F811
    ) -> None:
        """Two sends from one task, the second from a mirror the daemon's fetch rolled back.

        It picked the first's id, its push was rejected, and the re-applied write
        put it over the first: both peers ran it, and the join resumed on one answer.
        """
        from lrd.federation.fleet import Fleet, FleetConfig

        coord, bob, dave = fleet4["coord"], fleet4["bob"], fleet4["dave"]
        task = running_task(coord)
        stale = Fleet(
            tmp_path / "coord-stale" / "data",
            FleetConfig(remote=remote),
            "coord",
            key_path=coord.data_path / "private" / "keys" / "id_ed25519",
        )
        assert stale.fetch().success  # its view, before the first send lands

        first = coord.fleet.send(
            FleetMessage(task_id=task.task_id, to="bob", goal="load on bob?", intent="ask")
        )
        second = stale.send(
            FleetMessage(task_id=task.task_id, to="dave", goal="load on dave?", intent="ask")
        )
        assert first.value == task.task_id and second.value == f"{task.task_id}~2"
        for sent in (first, second):
            coord.bbs.note_sent(task.task_id, str(sent.value), "ask")

        coord.fleet.fetch()
        assert {m.task_id: m.to for m in coord.fleet.outbox()} == {
            task.task_id: "bob",
            f"{task.task_id}~2": "dave",
        }
        coord.bbs.park_for_peer(task.task_id)
        for peer, load in ((bob, "0.1"), (dave, "0.2")):
            assert peer.connector.sync()["imported"] == 1
            finish_imported(peer, f"{peer.name}: {load}")
            if peer is bob:
                assert coord.connector.sync()["closed"] == 0  # dave's answer is still owed
        assert coord.connector.sync()["closed"] == 1
        back = coord.bbs.get_task(task.task_id).value
        assert "bob: 0.1" in back.context and "dave: 0.2" in back.context

    def test_an_id_the_board_used_is_not_reused(self, fleet4: dict[str, Instance]) -> None:
        coord = fleet4["coord"]
        sent = coord.fleet.send(
            FleetMessage(task_id="t1", to="bob", goal="again?"), taken={"t1", "t1~2"}
        )
        assert sent.value == "t1~3" and coord.fleet.outbox()[0].on_task == "t1"

    def test_a_resumed_run_is_told_who_answered_what(
        self, fleet4: dict[str, Instance], after_deadline
    ) -> None:
        coord, bob, carol, dave = (fleet4[n] for n in ("coord", "bob", "carol", "dave"))
        task = running_task(coord)
        ids = fan_out(coord, task, ["bob", "carol", "dave"], deadline=deadline_in("10m"))
        bob.connector.sync()
        carol.connector.sync()
        dave.connector.sync()
        finish_imported(bob, "bob: load 0.42")
        after_deadline()
        assert coord.connector.sync()["closed"] == 1

        told = coord.bbs.get_task(task.task_id).value.peer_result
        assert (
            f'- bob (message {ids[0]}, you asked "Load on cluster bob?"):\n  bob: load 0.42' in told
        )
        assert f"- carol (message {ids[1]}" in told
        assert "  no answer from carol (declined: missing cluster:carol)" in told
        assert "  no answer from dave (timeout: deadline" in told

    def test_the_resume_prompt_carries_the_attribution(self, fleet4: dict[str, Instance]) -> None:
        from types import SimpleNamespace

        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        coord, bob = fleet4["coord"], fleet4["bob"]
        task = running_task(coord)
        fan_out(coord, task, ["bob"])
        bob.connector.sync()
        finish_imported(bob, "bob: load 0.42")
        coord.connector.sync()
        back = coord.bbs.get_task(task.task_id).value
        back.session = "sess-1"

        daemon = AgentDaemon(coord.data_path, DaemonConfig())
        plan = daemon._resume_plan(back, SimpleNamespace(resumes_sessions=True))
        assert plan is not None and plan[0] == "sess-1"
        assert "- bob (message" in plan[1] and "bob: load 0.42" in plan[1]
