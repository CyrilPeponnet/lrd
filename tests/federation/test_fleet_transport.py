"""The fleet transport contract (`federation/transport.py`), run against every backend.

A new backend is added to `BACKENDS` and must pass all of this unchanged.
`test_fleet.py` then runs the whole protocol above the transport over it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from lrd.federation.transport import (
    NO_REMOTE,
    UNREACHABLE,
    FleetTransport,
    GitTransport,
    MemoryTransport,
    hub,
    transport_for,
)


@dataclass
class Backend:
    """A remote, and a way to make it unreachable."""

    remote: str
    data_root: Path
    cut: Callable[[], None]

    def transport(self, agent_id: str, machine: str = "") -> FleetTransport:
        """An agent's transport; `machine` gives the same agent a second local mirror."""
        return transport_for(self.remote, self.data_root / (machine or agent_id), agent_id)


def _git(tmp_path: Path) -> Backend:
    path = tmp_path / "fleet.git"
    subprocess.run(["git", "init", "--bare", "-q", str(path)], check=True)
    return Backend(str(path), tmp_path, lambda: path.rename(tmp_path / "gone.git"))


def _memory(tmp_path: Path) -> Backend:
    name = str(tmp_path)

    def cut() -> None:
        hub(name).reachable = False

    return Backend(f"memory://{name}", tmp_path, cut)


BACKENDS = {"git": _git, "memory": _memory}


@pytest.fixture(params=sorted(BACKENDS))
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    return BACKENDS[request.param](tmp_path)


class TestReading:
    def test_an_empty_fleet_is_not_an_error(self, backend: Backend) -> None:
        alice = backend.transport("alice")
        assert alice.refresh().success
        assert alice.own().version == "" and alice.own().tree == {}
        assert alice.peers() == {}

    def test_a_write_is_invisible_to_a_peer_until_it_refreshes(self, backend: Backend) -> None:
        alice, bob = backend.transport("alice"), backend.transport("bob")
        assert bob.refresh().success
        assert alice.write_own({"card.json": "a"}, "").ok

        assert bob.peers() == {}, "peers() read the network"
        assert bob.refresh().success
        assert bob.peers()["alice"].tree == {"card.json": "a"}

    def test_peers_exclude_self_and_are_ordered(self, backend: Backend) -> None:
        for name in ("carol", "alice", "bob"):
            assert backend.transport(name).write_own({"card.json": name}, "").ok
        bob = backend.transport("bob")
        assert bob.refresh().success
        assert list(bob.peers()) == ["alice", "carol"]

    def test_reads_need_no_network_once_refreshed(self, backend: Backend) -> None:
        alice, bob = backend.transport("alice"), backend.transport("bob")
        assert alice.write_own({"card.json": "a"}, "").ok
        assert bob.write_own({"card.json": "b"}, "").ok
        assert bob.refresh().success

        backend.cut()
        assert bob.own().tree == {"card.json": "b"}
        assert bob.peers()["alice"].tree == {"card.json": "a"}

    def test_a_tree_comes_back_as_it_was_written(self, backend: Backend) -> None:
        """Paths and contents are opaque: nested, non-JSON, non-ASCII."""
        tree = {
            "card.json": "not json {",
            "outbox/t1.json": '{"goal": "médiane"}',
            "procedures/deep/nested/x.md": "- a lesson\n",
        }
        alice, bob = backend.transport("alice"), backend.transport("bob")
        assert alice.write_own(tree, "").ok
        assert bob.refresh().success
        assert bob.peers()["alice"].tree == tree
        assert alice.own().tree == tree

    def test_snapshots_are_copies(self, backend: Backend) -> None:
        alice = backend.transport("alice")
        assert alice.write_own({"card.json": "a"}, "").ok
        alice.own().tree["card.json"] = "MUTATED"
        assert alice.own().tree == {"card.json": "a"}


class TestWriting:
    def test_a_write_is_its_own_at_once(self, backend: Backend) -> None:
        alice = backend.transport("alice")
        written = alice.write_own({"card.json": "a"}, "")
        assert written.ok and alice.own().version == written.version

    def test_every_write_is_a_new_version(self, backend: Backend) -> None:
        alice = backend.transport("alice")
        first = alice.write_own({"card.json": "a"}, "")
        second = alice.write_own({"card.json": "b"}, first.version)
        assert second.ok and second.version != first.version

    def test_a_stale_expected_version_is_a_conflict_and_writes_nothing(
        self, backend: Backend
    ) -> None:
        alice = backend.transport("alice")
        first = alice.write_own({"card.json": "a"}, "")
        assert alice.write_own({"card.json": "b"}, first.version).ok

        stale = alice.write_own({"card.json": "c"}, first.version)
        assert stale.conflict and not stale.ok

        bob = backend.transport("bob")
        assert bob.refresh().success
        assert bob.peers()["alice"].tree == {"card.json": "b"}

    def test_writing_as_new_over_an_existing_tree_is_a_conflict(self, backend: Backend) -> None:
        assert backend.transport("alice").write_own({"card.json": "a"}, "").ok
        fresh = backend.transport("alice", machine="second")
        assert fresh.write_own({"card.json": "b"}, "").conflict

    def test_agents_never_conflict_with_each_other(self, backend: Backend) -> None:
        alice, bob = backend.transport("alice"), backend.transport("bob")
        a = b = ""
        for i in range(3):  # interleaved, no refresh between them
            a = alice.write_own({"n": f"a{i}"}, a).version
            b = bob.write_own({"n": f"b{i}"}, b).version
            assert a and b

    def test_an_unreachable_remote_is_an_error_not_a_conflict(self, backend: Backend) -> None:
        alice = backend.transport("alice")
        backend.cut()
        refreshed = alice.refresh()
        assert not refreshed.success and (refreshed.error or "").startswith(UNREACHABLE)
        written = alice.write_own({"card.json": "a"}, "")
        assert not written.ok and not written.conflict and written.error


class TestTheRemoteIsAuthoritative:
    def test_a_lost_mirror_is_recovered_by_a_refresh(self, backend: Backend) -> None:
        assert backend.transport("alice").write_own({"card.json": "a"}, "").ok
        again = backend.transport("alice", machine="rebuilt")
        assert again.own().tree == {}
        assert again.refresh().success
        assert again.own().tree == {"card.json": "a"}

    def test_a_write_from_another_machine_is_adopted(self, backend: Backend) -> None:
        here = backend.transport("alice")
        there = backend.transport("alice", machine="there")
        first = here.write_own({"card.json": "a"}, "")
        assert there.refresh().success
        assert there.write_own({"card.json": "b"}, first.version).ok

        assert here.write_own({"card.json": "c"}, first.version).conflict
        assert here.refresh().success
        assert here.own().tree == {"card.json": "b"}


class TestSelection:
    def test_memory_and_git_by_scheme(self, tmp_path: Path) -> None:
        assert isinstance(transport_for(f"memory://{tmp_path}", tmp_path, "a"), MemoryTransport)
        assert isinstance(transport_for(str(tmp_path / "r.git"), tmp_path, "a"), GitTransport)

    def test_no_remote_fails_clearly(self, tmp_path: Path) -> None:
        lonely = transport_for("", tmp_path, "lonely")
        assert (lonely.refresh().error or "") == NO_REMOTE
        assert lonely.write_own({"card.json": "a"}, "").error == NO_REMOTE

    def test_each_backend_names_its_binding_and_address(self, tmp_path: Path) -> None:
        git_t = transport_for(str(tmp_path / "r.git"), tmp_path, "alice")
        assert (git_t.binding, git_t.address) == ("GIT+JSON", "refs/lrd/alice")
        mem = transport_for(f"memory://{tmp_path}", tmp_path, "alice")
        assert mem.binding and mem.address.endswith("alice")
