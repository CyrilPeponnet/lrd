"""The daemon does what a confined run asked for (`orchestration/outbox.py`).

The task is the one whose run was given the outbox, never one a request
names; what it may ask for is a short list, each done with the checks the
daemon would apply to its own work.
"""

import asyncio
import json
from pathlib import Path

import pytest

from lrd.core import outbox


@pytest.fixture
def daemon(tmp_path: Path):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, load_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp_path / "data"
    data.mkdir()
    save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
    daemon = AgentDaemon(data, DaemonConfig())
    agent = load_agent(data / "agent.md")
    daemon._agent = agent
    daemon._bbs = BBS(data, agent.name, agent.fingerprint)
    return daemon


def _ask(daemon, work_dir: Path, kind: str, request: dict) -> Path:
    box = outbox.for_work_dir(daemon.data_path, work_dir)
    box.mkdir(parents=True, exist_ok=True)
    (box / f"{kind}.{len(list(box.iterdir()))}.json").write_text(json.dumps(request))
    return box


def _events(daemon, name: str) -> list[dict]:
    from lrd.core import runlog

    return list(runlog.read(daemon.data_path, name))


class TestWhatARunMayAskFor:
    def test_a_lesson_is_recorded_under_the_task_that_asked(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        box = _ask(
            daemon,
            work,
            "memory.add",
            {"text": "Staging lives on db-2", "file": "world/staging", "source": "operator"},
        )

        asyncio.run(daemon._close_outbox(work))

        text = (daemon.data_path / "memory" / "world" / "staging.md").read_text()
        assert "db-2" in text and "[source: task:task-1;" in text
        assert not box.exists()

    def test_a_task_is_filed_on_this_board_and_waits_for_a_person(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "bbs.submit", {"goal": "Tidy the changelog", "priority": "high"})

        asyncio.run(daemon._close_outbox(work))

        (filed,) = daemon._bbs.get_all_tasks()
        assert filed.goal == "Tidy the changelog" and filed.priority == "high"
        assert "filed by task:task-1" in filed.context
        assert filed.state.value == "pending"

    def test_a_defect_that_does_not_reproduce_is_not_filed(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        work.mkdir(parents=True)
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "bbs.submit", {"goal": "Fix x", "kind": "defect", "verifier": "true"})

        asyncio.run(daemon._close_outbox(work))

        assert daemon._bbs.get_all_tasks() == []
        assert any(
            "does not fail" in e.get("reason", "") for e in _events(daemon, "outbox_refused")
        )

    def test_work_for_a_peer_needs_a_fleet_and_a_verified_peer(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "do x"})

        asyncio.run(daemon._close_outbox(work))

        assert [e["kind"] for e in _events(daemon, "outbox_refused")] == ["fleet.send"]

    def test_an_unknown_request_is_refused(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "bbs.approve", {"task_id": "x"})

        asyncio.run(daemon._close_outbox(work))

        assert [e["kind"] for e in _events(daemon, "outbox_refused")] == ["bbs.approve"]


class TestAnOutboxNobodyOwns:
    def test_its_requests_are_dropped(self, daemon) -> None:
        """Catches: a run writing into another outbox (or one left from
        before a restart) and the daemon acting on it for nobody."""
        work = daemon.data_path / "workspace" / "tasks" / "stale"
        box = _ask(daemon, work, "bbs.submit", {"goal": "Injected"})

        asyncio.run(daemon._drain_outboxes())

        assert daemon._bbs.get_all_tasks() == []
        assert not box.exists()
        assert _events(daemon, "outbox_dropped")

    def test_a_running_task_s_requests_are_done_while_it_runs(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        box = _ask(daemon, work, "bbs.submit", {"goal": "Later"})

        asyncio.run(daemon._drain_outboxes())

        assert len(daemon._bbs.get_all_tasks()) == 1
        assert box.exists()  # still the running task's


class TestAPeerARunMayReach:
    """A confined run's `fleet send` leaves the instance with whatever the run could read:
    the peer must be one an operator trusted, with the key the trust record pins."""

    def _fleet(self, daemon, fingerprint: str):
        from lrd.core.result import Result

        sent: list = []

        class Peer:
            agent_id, verified, procedures = "b-02", True, {"deploy.md": "# deploy\n"}

        Peer.fingerprint = fingerprint

        class Fleet:
            def peers(self):
                return [Peer()]

            def outbox(self):
                return []

            def send(self, message, origin_depth=0, taken=()):
                message.depth = origin_depth + 1
                sent.append(message)
                return Result.ok(message.task_id)  # the id it was sent under

        daemon._fleet = Fleet()
        return sent

    def _send(self, daemon) -> None:
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "do x"})
        asyncio.run(daemon._close_outbox(work))

    def test_a_peer_nobody_trusted_is_refused(self, daemon) -> None:
        sent = self._fleet(daemon, "SHA256:b02")
        self._send(daemon)
        assert sent == []

    def test_a_trusted_name_with_another_key_is_refused(self, daemon) -> None:
        from lrd.federation.bbs import TrustLevel

        daemon._bbs.set_trust("b-02", "SHA256:the-real-one", TrustLevel.TRUSTED)
        sent = self._fleet(daemon, "SHA256:an-impostor")
        self._send(daemon)
        assert sent == []

    def test_a_trusted_peer_is_sent_to(self, daemon) -> None:
        from lrd.federation.bbs import TrustLevel

        daemon._bbs.set_trust("b-02", "SHA256:b02", TrustLevel.TRUSTED)
        sent = self._fleet(daemon, "SHA256:b02")
        self._send(daemon)
        assert [m.to for m in sent] == ["b-02"]

    def test_meta_deadline_and_depth_travel_with_the_message(self, daemon) -> None:
        from lrd.federation.bbs import TrustLevel

        daemon._bbs.set_trust("b-02", "SHA256:b02", TrustLevel.TRUSTED)
        sent = self._fleet(daemon, "SHA256:b02")
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        request = {
            "to": "b-02",
            "goal": "load?",
            "intent": "ask",
            "meta": {"surface": "teams"},
            "deadline": "2030-01-01T00:00:00+00:00",
        }
        _ask(daemon, work, "fleet.send", request)
        asyncio.run(daemon._close_outbox(work))
        (message,) = sent
        assert message.meta == {"surface": "teams"} and message.intent == "ask"
        assert message.deadline == "2030-01-01T00:00:00+00:00" and message.depth == 1

    def test_what_it_sends_is_noted_on_its_task_so_settle_waits(self, daemon) -> None:
        from lrd.federation.bbs import TrustLevel

        daemon._bbs.set_trust("b-02", "SHA256:b02", TrustLevel.TRUSTED)
        self._fleet(daemon, "SHA256:b02")
        task = daemon._bbs.publish_task(
            goal="g", submitter_id="cyril", submitter_fingerprint="SHA256:x"
        ).value
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, task.task_id)
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "load?", "intent": "ask"})
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "do it"})
        asyncio.run(daemon._close_outbox(work))
        assert daemon._bbs.get_task(task.task_id).value.fleet_sent == {
            task.task_id: "ask",
            f"{task.task_id}~2": "delegate",
        }

    def test_bad_meta_or_deadline_is_refused(self, daemon) -> None:
        from lrd.federation.bbs import TrustLevel

        daemon._bbs.set_trust("b-02", "SHA256:b02", TrustLevel.TRUSTED)
        sent = self._fleet(daemon, "SHA256:b02")
        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "x", "meta": {"k": "v" * 600}})
        _ask(daemon, work, "fleet.send", {"to": "b-02", "goal": "y", "deadline": "tomorrow"})
        asyncio.run(daemon._close_outbox(work))
        assert sent == []

    def test_requests_past_the_limit_are_dropped(self, daemon) -> None:
        from lrd.runtime.orchestration import outbox as handlers

        work = daemon.data_path / "workspace" / "tasks" / "t-1"
        daemon._own_outbox(work, "task-1")
        for n in range(handlers.MAX_REQUESTS + 5):
            _ask(daemon, work, "bbs.submit", {"goal": f"goal {n}"})
        asyncio.run(daemon._close_outbox(work))
        assert len(_events(daemon, "outbox_done")) == handlers.MAX_REQUESTS
