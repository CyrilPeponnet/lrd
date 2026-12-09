"""Where the fleet's trees live: the one seam between LRD and its substrate.

The fleet is replicated state, not a message bus. Each agent owns exactly one
**tree** (path → text: its card, ledger, outbox, acceptances, refusals,
results, skills, procedures, roster) and publishes the whole of it at once.
Every agent reads every other agent's tree. Delegation is a fold over those
trees: a message is a file in the sender's `outbox/`, an import happens once
because its id is in the recipient's own `accepted/`, a result is a file in
the recipient's `results/`, and closing work drops the message from the
outbox. None of that is the transport's business.

So a transport stores and moves trees, and knows nothing of cards,
signatures, trust or messages. `Fleet` (`federation/fleet.py`) owns all of
those, above this interface, identically for every backend.

The contract
------------

A backend implements five things. `tests/federation/test_fleet_transport.py`
runs the same contract against every backend, and `tests/federation/test_fleet.py`
runs the whole fleet protocol over each of them.

``address``
    Where this agent's tree is, for the card (`refs/lrd/<id>` on git).
``binding``
    The A2A `protocolBinding` the card declares (`GIT+JSON` on git).
``refresh() -> Result[None]``
    The only read that touches the network. Copies every agent's current
    tree, this agent's included, into a **local mirror**. An empty fleet is
    not an error. An unconfigured remote fails with ``no fleet remote
    configured``, an unreachable one with ``fleet remote unreachable: …``.
    The remote is authoritative for every tree, this agent's own included:
    after a refresh, `own()` is what the remote holds. That is what lets the
    mirror be thrown away (a wiped workspace, a second machine).
``own() -> Snapshot`` and ``peers() -> {agent_id: Snapshot}``
    Read the mirror only, never the network: they run on every TAB, in
    confined runs that may not fetch, and many times per sync cycle.
    `peers()` excludes this agent and is ordered by agent id. A snapshot's
    `version` is opaque and changes whenever its tree does.
``write_own(tree, expected, summary) -> Written``
    Replace this agent's tree with `tree`, as one atomic write, only if the
    remote still holds version `expected` ("" for none). If it moved, return
    `Written(conflict=True)` and change nothing: `Fleet.publish` then
    refreshes and re-applies its change to what the remote holds. On success
    the mirror holds the new version at once. `summary` is a log line for
    backends that keep history.

What a backend must not do
--------------------------

- Interpret a tree. Paths and contents are opaque text.
- Let one agent's write touch another agent's tree. A backend that can
  enforce this (per-prefix or per-subject permissions) should, but the
  fleet does not rely on it: every tree carries `state.sig`, a signature
  by its agent's key over every other file and the agent's id. A tree that
  was edited, or copied under another agent's name, stops verifying.
- Rely on the network in `own()` or `peers()`.

What signing does not cover: an attacker with write access to the remote can
replace a tree with an *older* tree the same agent signed. Re-imports are
already prevented by the recipient's own `accepted/`; a resurrected
outbox message is the residual risk.

Backends
--------

- `GitTransport`: the default. Any git remote, one ref per agent outside
  `refs/heads/`, nothing exposed and nothing to operate.
- `MemoryTransport`: one process, no persistence (``memory://<name>``). For
  tests of the protocol above the transport, and as the smallest example of
  a backend.

An S3 or NATS JetStream backend maps directly: one object or one KV key per
agent holding its tree, with a conditional write (S3 `If-Match`, a JetStream
KV revision) as the `expected` check and a KV watch in place of polling.
"""

from __future__ import annotations

import itertools
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from lrd.core import git
from lrd.core.result import Result

Tree = dict[str, str]

NO_REMOTE = "no fleet remote configured"
UNREACHABLE = "fleet remote unreachable"

# Peers are fetched into their own namespace so a fetch never clobbers the ref
# this agent writes.
PEER_NAMESPACE = "refs/fleet"

MEMORY_SCHEME = "memory://"


@dataclass(frozen=True)
class Snapshot:
    """One agent's tree at one version. `version` is "" when nothing is published."""

    version: str = ""
    tree: Tree = field(default_factory=dict)


@dataclass(frozen=True)
class Written:
    """What `write_own` did."""

    version: str = ""
    conflict: bool = False  # the remote moved since `expected`: nothing was written
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.version) and not self.conflict and not self.error


class FleetTransport(ABC):
    """Stores and moves each agent's tree. See the module docstring for the contract."""

    binding: str = ""

    def __init__(self, agent_id: str):
        self.agent_id = agent_id

    @property
    @abstractmethod
    def address(self) -> str:
        """Where this agent's tree is, as the card names it."""

    @abstractmethod
    def refresh(self) -> Result[None]:
        """Copy every agent's tree from the remote into the local mirror."""

    @abstractmethod
    def own(self) -> Snapshot:
        """This agent's tree, from the mirror."""

    @abstractmethod
    def peers(self) -> dict[str, Snapshot]:
        """Every other agent's tree, from the mirror, ordered by agent id."""

    @abstractmethod
    def write_own(self, tree: Tree, expected: str, summary: str = "") -> Written:
        """Replace this agent's tree if the remote still holds `expected`."""


def transport_for(
    remote: str, data_path: str | Path, agent_id: str, namespace: str = "refs/lrd"
) -> FleetTransport:
    """The backend a fleet remote names: ``memory://<name>``, or else git."""
    if remote.startswith(MEMORY_SCHEME):
        return MemoryTransport(hub(remote[len(MEMORY_SCHEME) :]), agent_id)
    return GitTransport(Path(data_path), remote, agent_id, namespace)


# --- git -------------------------------------------------------------------


class GitTransport(FleetTransport):
    """Each agent owns one ref, ``refs/lrd/<agent-id>``, and writes nothing else.

    `git push` is atomic per ref and distinct refs never conflict, so there is
    no contention at any fleet size. Refs live outside ``refs/heads/``, so
    nothing is checked out and nothing shows up in `git branch`. The local
    repository (``workspace/fleet/repo.git``) is the mirror: peers are fetched
    into ``refs/fleet/*``, and it is ephemeral because the remote holds the truth.
    """

    binding = "GIT+JSON"

    def __init__(self, data_path: Path, remote: str, agent_id: str, namespace: str = "refs/lrd"):
        super().__init__(agent_id)
        self.remote = remote
        self.namespace = namespace
        self.repo = data_path / "workspace" / "fleet" / "repo.git"
        #: (commit, tree) for `own()`. Keyed on the commit so it invalidates
        #: itself when the ref moves, whoever moved it. One sync cycle reads
        #: its own tree eight or nine times; without this each read streamed
        #: every blob again.
        self._own_cache: tuple[str, Tree] | None = None

    @property
    def address(self) -> str:
        return f"{self.namespace}/{self.agent_id}"

    def _open(self) -> Result[Path]:
        if not self.remote:
            return Result.fail(NO_REMOTE)
        if not (self.repo / "HEAD").exists():
            self.repo.parent.mkdir(parents=True, exist_ok=True)
            if not git.init(self.repo, bare=True):
                return Result.fail(f"could not create {self.repo}")
        git.set_remote("fleet", self.remote, self.repo)
        return Result.ok(self.repo)

    def refresh(self) -> Result[None]:
        opened = self._open()
        if not opened.success:
            return Result.fail(opened.error or "fleet unavailable")
        unreachable = (
            "does not appear to be a git repository",
            "Repository not found",
            "not found",
        )
        # One ls-remote first: an idle fleet costs that and no fetch.
        listed, advertised, error = git.ls_remote("fleet", f"{self.namespace}/*", self.repo)
        if not listed and any(marker in error for marker in unreachable):
            return Result.fail(f"{UNREACHABLE}: {error}")
        if not listed or self._mirrored() != self._as_mirrored(advertised):
            ok, error = git.fetch("fleet", f"+{self.namespace}/*:{PEER_NAMESPACE}/*", self.repo)
            # An empty fleet is not an error; an unreachable one is.
            if not ok and any(marker in error for marker in unreachable):
                return Result.fail(f"{UNREACHABLE}: {error}")
        # The remote is authoritative for our own ref too, and only we write
        # it, so adopting what it holds is safe. It recovers a wiped mirror and
        # catches up with a write made from another machine.
        remote_own = git.resolve_ref(f"{PEER_NAMESPACE}/{self.agent_id}", self.repo)
        if remote_own and remote_own != git.resolve_ref(self.address, self.repo):
            git.update_ref(self.address, remote_own, self.repo)
        return Result.ok(None)

    def _mirrored(self) -> dict[str, str]:
        """The peer refs the mirror holds, as ref -> object id."""
        return git.list_refs(PEER_NAMESPACE, self.repo)

    def _as_mirrored(self, advertised: dict[str, str]) -> dict[str, str]:
        """The remote's refs, renamed to where a fetch would put them."""
        prefix = f"{self.namespace}/"
        return {
            f"{PEER_NAMESPACE}/{ref[len(prefix) :]}": oid
            for ref, oid in advertised.items()
            if ref.startswith(prefix)
        }

    def own(self) -> Snapshot:
        if not self.repo.exists():
            return Snapshot()
        commit = git.resolve(self.address, self.repo)
        if not commit:
            return Snapshot()
        if self._own_cache is None or self._own_cache[0] != commit:
            self._own_cache = (commit, git.read_tree(self.address, self.repo))
        return Snapshot(commit, dict(self._own_cache[1]))

    def peers(self) -> dict[str, Snapshot]:
        if not self.repo.exists():
            return {}
        found = {}
        for ref, commit in sorted(git.list_refs(PEER_NAMESPACE, self.repo).items()):
            agent_id = ref.rsplit("/", 1)[-1]
            if agent_id != self.agent_id:
                found[agent_id] = Snapshot(commit, git.read_tree(ref, self.repo))
        return found

    def write_own(self, tree: Tree, expected: str, summary: str = "") -> Written:
        opened = self._open()
        if not opened.success:
            return Written(error=opened.error or "fleet unavailable")
        blob_tree = git.write_tree(tree, self.repo)
        message = f"fleet: {summary}" if summary else f"fleet: {self.agent_id}"
        commit = git.commit_tree(blob_tree, message, self.repo, parent=expected)
        if not commit:
            return Written(error="could not commit fleet state")
        # Push the commit itself and move the local ref only once the remote
        # has it, so a rejected write leaves the mirror as the remote is.
        # Not forced: a remote that moved past `expected` rejects it.
        ok, error = git.push("fleet", f"{commit}:{self.address}", self.repo)
        if not ok:
            rejected = ("rejected", "non-fast-forward", "fetch first")
            return Written(conflict=any(m in error for m in rejected), error=error)
        git.update_ref(self.address, commit, self.repo)
        git.update_ref(f"{PEER_NAMESPACE}/{self.agent_id}", commit, self.repo)
        return Written(version=commit)


# --- memory ----------------------------------------------------------------


@dataclass
class MemoryHub:
    """The remote of `MemoryTransport`: every agent's tree, in this process."""

    trees: dict[str, Snapshot] = field(default_factory=dict)
    reachable: bool = True
    _versions: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def put(self, agent_id: str, tree: Tree) -> str:
        """Store a tree under `agent_id` unconditionally, as a remote would let anyone."""
        version = str(next(self._versions))
        self.trees[agent_id] = Snapshot(version, dict(tree))
        return version


_HUBS: dict[str, MemoryHub] = {}


def hub(name: str) -> MemoryHub:
    """The hub ``memory://<name>`` names, created on first use."""
    return _HUBS.setdefault(name, MemoryHub())


class MemoryTransport(FleetTransport):
    """Trees in a `MemoryHub`, with a mirror per transport as git has.

    The mirror is what makes it faithful: a peer's write is invisible until
    `refresh()`, exactly as on git, so tests of the protocol above it see
    the same staleness a real fleet does.
    """

    binding = "MEMORY+JSON"

    def __init__(self, store: MemoryHub, agent_id: str):
        super().__init__(agent_id)
        self.hub = store
        self._mirror: dict[str, Snapshot] = {}

    @property
    def address(self) -> str:
        return f"memory/{self.agent_id}"

    def refresh(self) -> Result[None]:
        if not self.hub.reachable:
            return Result.fail(f"{UNREACHABLE}: memory hub is down")
        self._mirror = dict(self.hub.trees)
        return Result.ok(None)

    def own(self) -> Snapshot:
        found = self._mirror.get(self.agent_id)
        return Snapshot(found.version, dict(found.tree)) if found else Snapshot()

    def peers(self) -> dict[str, Snapshot]:
        return {
            agent_id: Snapshot(snap.version, dict(snap.tree))
            for agent_id, snap in sorted(self._mirror.items())
            if agent_id != self.agent_id
        }

    def write_own(self, tree: Tree, expected: str, summary: str = "") -> Written:  # noqa: ARG002
        if not self.hub.reachable:
            return Written(error=f"{UNREACHABLE}: memory hub is down")
        current = self.hub.trees.get(self.agent_id, Snapshot())
        if current.version != expected:
            return Written(conflict=True, error="the remote moved")
        version = self.hub.put(self.agent_id, tree)
        self._mirror[self.agent_id] = self.hub.trees[self.agent_id]
        return Written(version=version)
