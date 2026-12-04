"""The gateway holds each surface to its level and notices a dead daemon.

Control center task 8: a `read` surface's POST is refused; stopping the
daemon produces exactly one alert within two heartbeat intervals.
"""

from __future__ import annotations

import fcntl
from pathlib import Path

import pytest

from lrd.federation import notify, people
from lrd.federation.bbs import BBS
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair
from lrd.runtime.gateway import Gateway, Surface


@pytest.fixture
def gw(tmp_path: Path) -> Gateway:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    bbs = BBS(data, "me", fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip()))
    for name, role, account in (("cyril", "operator", "owui:1"), ("ana", "member", "owui:7")):
        people.put(data, people.Person(person_id=name, role=role))
        assert people.link(data, people.issue_code(data, account), name).success
    surfaces = [
        Surface("viewer", "t-read", "read"),
        Surface("digest", "t-poll", "poll"),
        Surface("owui", "t-act", "act"),
    ]
    return Gateway(data, bbs, surfaces, heartbeat=0.05)


def _h(token: str, account: str = "owui:1") -> dict[str, str]:
    return {"authorization": f"Bearer {token}", "x-lrd-account": account}


class TestTheCeiling:
    def test_a_read_surface_cannot_post(self, gw: Gateway) -> None:
        reply = gw.handle("POST", "/tasks", _h("t-read"), {"goal": "tidy"})
        assert reply.status == 403 and "needs act" in reply.body["error"]
        assert gw.bbs.get_all_tasks() == []

    def test_an_act_surface_can(self, gw: Gateway) -> None:
        reply = gw.handle("POST", "/tasks", _h("t-act"), {"goal": "tidy"})
        assert reply.status == 200 and reply.body["state"] == "approved"  # an operator's
        assert reply.body["requested_by"] == "person:cyril"

    def test_polling_needs_poll_reading_does_not(self, gw: Gateway) -> None:
        assert gw.handle("GET", "/notifications", _h("t-read")).status == 403
        assert gw.handle("GET", "/notifications", _h("t-poll")).status == 200
        assert gw.handle("GET", "/tasks", _h("t-read")).status == 200

    def test_an_unknown_token_or_unlinked_account_gets_nothing(self, gw: Gateway) -> None:
        assert gw.handle("GET", "/tasks", _h("nope")).status == 401
        assert gw.handle("GET", "/tasks", _h("t-act", "owui:99")).status == 403
        # except asking to be linked
        linked = gw.handle("POST", "/auth/link", _h("t-read", "owui:99"))
        assert linked.status == 200 and linked.body["code"]


class TestEverythingGoesThroughTheCommands:
    def test_a_member_sees_only_their_own(self, gw: Gateway) -> None:
        gw.handle("POST", "/tasks", _h("t-act"), {"goal": "operator work"})
        mine = gw.handle("POST", "/tasks", _h("t-act", "owui:7"), {"goal": "ana's"}).body
        listed = gw.handle("GET", "/tasks", _h("t-read", "owui:7")).body
        assert [t["task_id"] for t in listed] == [mine["task_id"]]
        assert len(gw.handle("GET", "/tasks", _h("t-read")).body) == 2

    def test_approve_cancel_and_their_refusals(self, gw: Gateway) -> None:
        task = gw.handle("POST", "/tasks", _h("t-act", "owui:7"), {"goal": "drop it"}).body
        own = gw.handle("POST", f"/tasks/{task['task_id']}/approve", _h("t-act", "owui:7"))
        assert own.status == 409 and "own request" in own.body["error"]
        cancelled = gw.handle(
            "POST", f"/tasks/{task['task_id']}/cancel", _h("t-act", "owui:7"), {"reason": "oops"}
        )
        assert cancelled.status == 200 and cancelled.body["state"] == "rejected"
        assert cancelled.body["reason"] == "cancelled by person:ana: oops"

    def test_a_thread_shows_the_exchanges(self, gw: Gateway) -> None:
        task = gw.handle("POST", "/tasks", _h("t-act"), {"goal": "plan"}).body
        gw.bbs.claim_task(task["task_id"])
        gw.bbs.ask(task["task_id"], "m1", "A or B?", ["A", "B"])
        thread = gw.handle("GET", f"/tasks/{task['task_id']}", _h("t-read")).body
        assert thread["asks"]["m1"]["question"] == "A or B?"
        answered = gw.handle("POST", "/messages/m1/answer", _h("t-act"), {"value": "A"})
        assert answered.status == 200


class TestTheDaemonCannotReportItsOwnDeath:
    def test_stopping_it_raises_one_alert(self, gw: Gateway) -> None:
        lock = gw.data_path / "workspace" / "daemon.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            assert gw.watch_daemon() is False  # up: nothing to say
            fcntl.flock(held, fcntl.LOCK_UN)
        assert gw.watch_daemon() is True  # first look after it stopped
        assert gw.watch_daemon() is False  # and only once
        alerts = [e for e in notify.since(gw.data_path) if e.kind == "alert"]
        assert len(alerts) == 1 and notify.OPERATORS in alerts[0].to


class TestOverTheWire:
    def test_a_real_request(self, gw: Gateway) -> None:
        import json
        import socket
        import threading
        import urllib.error
        import urllib.request

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        threading.Thread(target=gw.serve, kwargs={"port": port}, daemon=True).start()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/tasks",
            data=json.dumps({"goal": "tidy"}).encode(),
            headers={"Authorization": "Bearer t-act", "X-LRD-Account": "owui:1"},
            method="POST",
        )
        for _ in range(50):
            try:
                with urllib.request.urlopen(request, timeout=2) as reply:
                    assert json.loads(reply.read())["state"] == "approved"
                    return
            except urllib.error.URLError:  # not listening yet
                import time

                time.sleep(0.05)
        raise AssertionError("gateway never answered")
