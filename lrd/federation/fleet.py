"""Fleet federation: instance to instance, nothing exposed.

Design: docs/DESIGN.md, "Fleet". Each agent owns exactly one tree of files
(its card, ledger, outbox, acceptances, results, skills, procedures) and
writes nothing else. The fleet's view is a fold over every peer's tree: an
agent only ever publishes claims about itself.

Where the trees live is `federation/transport.py`: a git remote by default
(one ref per agent), or any backend that meets its contract. Everything that
gives a tree meaning is here, the same for every backend: the card and its
signature, `state.sig` over the whole tree, and how a change is applied.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lrd.core.result import Result
from lrd.federation.transport import (
    NO_REMOTE,
    FleetTransport,
    GitTransport,
    Snapshot,
    transport_for,
)

CARD_FILE = "card.json"
SIG_FILE = "card.sig"
OUTBOX = "outbox"
ACCEPTED = "accepted"
DECLINED = "declined"
RESULTS = "results"
SKILLS = "skills"
PROCEDURES = "procedures"
EXPIRED = "expired"  # asks whose deadline passed: a late answer to one is recorded, not resumed
ROSTER_FILE = "roster.json"
ROSTER_SIG_FILE = "roster.sig"

# A signature over the whole tree, by the agent's own key: every other file's
# digest and the agent's id. `card.sig` covers only the card, so without this
# anyone with write access to the remote could add a message to an agent's
# outbox, or a result, and it would be read as that agent's. Its own SSH
# signature namespace, so a state signature can never pass as a card's.
STATE_SIG_FILE = "state.sig"
STATE_NAMESPACE = "lrd-fleet-state"

# A2A protocol version each published interface claims. The spec's own format
# is major.minor ("0.3", "1.0"), and since v1.0.0 it lives on the interface
# rather than the card: one agent may expose several bindings at once.
A2A_VERSION = "1.0"

# How this agent is reached. A2A calls `protocolBinding` "an open form string,
# to be easily extended for other protocol bindings", which is what lets a
# fleet whose substrate is a git remote describe itself honestly instead of
# inventing an HTTPS endpoint it does not serve. An instance that later goes
# behind a host adds an interface; it does not change format.
GIT_BINDING = GitTransport.binding

# LRD's own fields, declared as an A2A extension rather than smuggled in as a
# top-level `x-lrd` key. `AgentExtension.params` is a free-form struct and is
# the spec's sanctioned home for this, so the card has no unknown top-level
# members and a strict parser accepts it whole.
LRD_EXTENSION_URI = "https://github.com/CyrilPeponnet/lrd/spec/fleet/v1"

# Evidence about this agent, published beside the card rather than inside it.
# The card is a pure function of what the instance *is* and must stay stable
# enough that a byte comparison answers "did anything change?"; the ledger
# moves with every task. Keeping them in separate files is what lets the card
# be published rarely and the ledger be published whenever it shifts.
LEDGER_FILE = "ledger.json"


def _now() -> str:
    return datetime.now(UTC).isoformat()


#: Limits on `FleetMessage.meta`: it is routing context, not a payload.
META_MAX_KEYS = 16
META_MAX_KEY = 64
META_MAX_VALUE = 512
META_MAX_BYTES = 4096


def check_meta(meta: Any) -> str:
    """Why `meta` is not acceptable, or "" when it is: a small str -> str map."""
    if not isinstance(meta, dict):
        return "meta must be a mapping of strings"
    if len(meta) > META_MAX_KEYS:
        return f"meta has {len(meta)} keys; at most {META_MAX_KEYS}"
    for key, value in meta.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return "meta keys and values must be strings"
        if not key or len(key) > META_MAX_KEY:
            return f"meta key {key[:40]!r} must be 1 to {META_MAX_KEY} characters"
        if len(value) > META_MAX_VALUE:
            return f"meta value for {key!r} is over {META_MAX_VALUE} characters"
    if len(json.dumps(meta).encode()) > META_MAX_BYTES:
        return f"meta is over {META_MAX_BYTES} bytes"
    return ""


def parse_duration(text: str) -> float:
    """Seconds in `300`, `90s`, `5m`, `2h` or `1d`. Raises ValueError otherwise."""
    value = str(text).strip().lower()
    scale = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(value[-1:], 0)
    number = float(value[:-1] if scale else value)
    seconds = number * (scale or 1)
    if seconds <= 0:
        raise ValueError(f"not a positive duration: {text}")
    return seconds


def deadline_in(text: str) -> str:
    """The ISO deadline `text` (a duration) from now, or "" for none."""
    if not str(text or "").strip():
        return ""
    from datetime import timedelta

    return (datetime.now(UTC) + timedelta(seconds=parse_duration(text))).isoformat()


def past_deadline(deadline: str, now: datetime | None = None) -> bool:
    """Whether an ISO deadline has passed; "" or unreadable never has."""
    if not deadline:
        return False
    try:
        when = datetime.fromisoformat(deadline)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) >= when


@dataclass
class FleetConfig:
    """Where the fleet lives, how often to look, and whose word counts."""

    remote: str = ""
    namespace: str = "refs/lrd"
    poll: float = 30.0
    # Agent whose signed roster admits members to this fleet ("" = none).
    authority: str = ""
    # That authority's fingerprint, pinned: without it, anyone who can write
    # to the remote could publish a roster under the authority's name.
    authority_fingerprint: str = ""
    # What direct kinship grants on its own: none | trusted | delegated.
    # `trusted` by default — family gets heard, not obeyed.
    lineage_trust: str = "trusted"
    # Most hops a piece of work may travel: 1 means imported work cannot be sent on.
    max_depth: int = 1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FleetConfig:
        return cls(
            remote=str(data.get("remote", "")),
            namespace=str(data.get("namespace", "refs/lrd")),
            poll=float(data.get("poll", 30.0)),
            authority=str(data.get("authority", "")),
            authority_fingerprint=str(data.get("authority_fingerprint", "")),
            lineage_trust=str(data.get("lineage_trust", "trusted")),
            max_depth=int(data.get("max_depth", 1)),
        )

    def lineage_level(self) -> Any:
        """`lineage_trust` as a TrustLevel, NONE when unset or unknown."""
        from lrd.federation.bbs import TrustLevel

        try:
            return TrustLevel(self.lineage_trust)
        except ValueError:
            return TrustLevel.NONE


@dataclass
class FleetMessage:
    """Work one agent addresses to another."""

    task_id: str  # the sender's id for it; the recipient keeps its own
    to: str
    goal: str
    context: str = ""
    verifier: str = ""
    priority: str = "normal"
    needs: list[str] = field(default_factory=list)  # capability tokens (core.capability)
    # What sort of work this is, carried across so the recipient records it
    # under the same label the sender used. Without it, peer-sent work lands
    # in the ledger's unlabelled bucket — and peer-sent work is the *only*
    # third-party-attested evidence there is, so the strongest signal in the
    # design was the one per-kind routing could not see.
    kind: str = ""
    from_id: str = ""
    from_fingerprint: str = ""
    created_at: str = field(default_factory=_now)
    # When this message was last put in front of a peer. `created_at` cannot
    # serve: re-addressing changes the recipient, and a clock that keeps
    # running from the original send would time the new one out immediately.
    addressed_at: str = field(default_factory=_now)
    # `delegate` — do this for me: the answer may complete the task.
    # `ask` — tell me so I can continue: the answer always resumes it.
    intent: str = "delegate"
    # The sender's task this exchange belongs to, when it is not `task_id`
    # itself. `task_id` is the exchange's id on the wire — outbox, results,
    # acceptances and refusals are all keyed by it — so a task's first
    # exchange uses the task's own id and every later one its own, with
    # `on_task` pointing home. A peer that predates the field ignores it and
    # answers under the exchange id, which is all the sender needs.
    on_task: str = ""
    # Sender's structured context, carried verbatim to the recipient's task (see `check_meta`).
    meta: dict[str, str] = field(default_factory=dict)
    # Hops this work has travelled; a recipient refuses more than its `max_depth`.
    depth: int = 1
    # When the sender stops waiting (ISO time, "" for never); a recipient refuses it after.
    deadline: str = ""

    @property
    def local_task(self) -> str:
        """The sender's task this message was sent on behalf of."""
        return self.on_task or self.task_id

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FleetMessage:
        known = cls.__dataclass_fields__
        message = cls(**{k: v for k, v in data.items() if k in known})
        # A peer's file is input: an unreadable depth is over any cap, a low one is 1.
        try:
            message.depth = max(int(message.depth), 1)
        except (TypeError, ValueError, OverflowError):
            message.depth = 1_000_000
        message.deadline = str(message.deadline or "")
        return message


@dataclass
class FleetResult:
    """The outcome of work executed for a peer."""

    task_id: str  # the sender's id, so they can match it
    outcome: str
    summary: str = ""
    score: float = 0.0
    executor: str = ""
    from_id: str = ""
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FleetResult:
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Peer:
    """Another agent's published state, read from its ref."""

    agent_id: str
    card: dict[str, Any] = field(default_factory=dict)
    signed: bool = False  # signature verified against the key in the card
    bound: bool = False  # that key really hashes to the fingerprint claimed
    intact: bool = False  # `state.sig` covers the whole tree, by that key, under this id
    outbox: list[FleetMessage] = field(default_factory=list)
    # Work this peer has taken on, as {task_id, local_task_id, from, ...}.
    # The sender reads these to tell "still thinking" from "never arrived":
    # an accepted task is being worked and must not be re-addressed.
    accepted: list[dict[str, Any]] = field(default_factory=list)
    # Work this peer has refused, as {task_id, from, reason, at}. A refusal is
    # published rather than merely not-accepted, so the sender learns in one
    # cycle instead of waiting out a timeout it cannot distinguish from a
    # peer that is simply slow.
    declines: list[dict[str, Any]] = field(default_factory=list)
    results: list[FleetResult] = field(default_factory=list)
    skills: dict[str, str] = field(default_factory=dict)
    # Reusable knowledge this peer is willing to share, as path -> content.
    # Patterns only: `entity` nodes are things in *this* peer's world and
    # `event` nodes are its history, neither of which means anything
    # elsewhere. The node type already draws the line — "reusable knowledge"
    # is what PATTERN is for — so the wire format follows it.
    procedures: dict[str, str] = field(default_factory=dict)
    # Candidate policies this peer is asking the fleet to score, and the
    # verdicts it has returned on others'. A vote is a replay delta computed
    # on the voter's *own* record — evidence the proposer never saw, which is
    # the only kind that is not already overfitted to.
    proposals: list[dict[str, Any]] = field(default_factory=list)
    votes: list[dict[str, Any]] = field(default_factory=list)  # path → content
    roster: str = ""  # membership document, when this peer is an authority
    roster_sig: str = ""  # its own signature: card.sig covers only the card
    # What this peer has actually delivered, per kind of work — see
    # `federation.ledger`. Self-reported like everything else on a peer's own
    # ref, but computed from its task history rather than written by hand.
    ledger: dict[str, Any] = field(default_factory=dict)

    @property
    def lrd(self) -> dict[str, Any]:
        return card_extension(self.card)

    @property
    def fingerprint(self) -> str:
        return str(self.lrd.get("fingerprint", ""))

    @property
    def public_key(self) -> str:
        return str(self.lrd.get("public_key", ""))

    @property
    def capability_tokens(self) -> list[str]:
        return [str(t) for t in self.lrd.get("capability_tokens") or []]

    @property
    def offer_needs(self) -> dict[str, list[str]]:
        """Reach each advertised offer depends on, by offer id."""
        declared = self.lrd.get("offer_needs")
        if not isinstance(declared, dict):
            return {}
        return {
            str(k): [str(t) for t in (v or [])] for k, v in declared.items() if isinstance(v, list)
        }

    @property
    def verified(self) -> bool:
        """Signed by the key it claims, that key matches its fingerprint, and the tree is intact.

        All three matter: a signature proves the card was not tampered with,
        the binding proves the signer is the identity the trust store knows,
        and `state.sig` proves every other file (outbox, results, procedures)
        is what that identity published, under its own name.
        """
        return self.signed and self.bound and self.intact

    @property
    def unverified_reason(self) -> str:
        """Why `verified` is false, in a few words, or "" when it is true."""
        if not self.signed:
            return "card is unsigned or its signature does not match"
        if not self.bound:
            return "key does not match its fingerprint"
        if not self.intact:
            return "its files are not signed by its key (tampered, or LRD older than 0.7)"
        return ""

    @property
    def advertised_skills(self) -> list[dict[str, Any]]:
        """This peer's **offers** — work it will accept, in A2A AgentSkill shape.

        Not the peer's SKILL.md files, which stay on its own side: those are
        context for its executor and are copied (`fleet adopt`) rather than
        delegated to. What is published here is what a stranger may send.
        """
        return [s for s in self.card.get("skills") or [] if isinstance(s, dict)]

    def describe(self) -> str:
        return str(self.card.get("description", ""))


def state_payload(agent_id: str, tree: dict[str, str]) -> bytes:
    """What `state.sig` signs: the agent's id and a digest of every other file.

    The id is inside, so a tree copied under another agent's name stops
    verifying. Digests rather than contents keep the signed input small and
    the same for any order of files.
    """
    import hashlib

    files = {
        path: hashlib.sha256(content.encode()).hexdigest()
        for path, content in sorted(tree.items())
        if path != STATE_SIG_FILE
    }
    return json.dumps({"agent": agent_id, "files": files}, sort_keys=True).encode()


def card_extension(card: dict[str, Any] | None) -> dict[str, Any]:
    """LRD's own fields out of a card, wherever that card puts them.

    Since v1.0 they live in `capabilities.extensions[].params` under
    `LRD_EXTENSION_URI`; before that they were a top-level `x-lrd` key. A
    fleet is upgraded one instance at a time and a peer publishing the old
    shape is not wrong, merely older, so both are read and the new one wins.
    """
    card = card or {}
    extensions = (card.get("capabilities") or {}).get("extensions") or []
    for extension in extensions:
        if isinstance(extension, dict) and extension.get("uri") == LRD_EXTENSION_URI:
            params = extension.get("params")
            if isinstance(params, dict):
                return params
    legacy = card.get("x-lrd")
    return legacy if isinstance(legacy, dict) else {}


def agent_skill(offer: Any) -> dict[str, Any] | None:
    """One offer as an A2A `AgentSkill`, or None when it says nothing.

    `id`, `name`, `description` and `tags` are all REQUIRED by the spec, so an
    offer missing them is completed rather than published half-formed — the
    card is read by other agents' models, and a skill with no description is
    worse than absent. Offers are written by hand in `agent.md` and by
    evolution, so this is where a loose shape becomes a strict one.
    """
    if isinstance(offer, str):
        offer = {"id": offer}
    if not isinstance(offer, dict):
        return None
    ident = str(offer.get("id") or offer.get("name") or "").strip()
    if not ident:
        return None
    tags = offer.get("tags")
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    skill: dict[str, Any] = {
        "id": ident,
        "name": str(offer.get("name") or ident).strip(),
        "description": str(offer.get("description") or "").strip(),
        "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
    }
    examples = offer.get("examples")
    if isinstance(examples, str):
        examples = [examples]
    if examples:
        skill["examples"] = [str(e).strip() for e in examples if str(e).strip()]
    return skill


def offer_reach(offers: list[Any]) -> dict[str, list[str]]:
    """What each offer needs to be reachable, as ``{offer id: [tokens]}``.

    A card said what an instance would *take on* and, separately, what it could
    *reach* — with nothing joining the two. So a router could not tell which
    reach an offer depended on, and the task's own `needs` are usually empty
    because a submitter rarely knows what the work requires. Matching fell
    through to keyword overlap on prose, which is the weakest signal there is.

    Declared per offer, this says it once, on the side that knows: the agent
    offering `security-review` knows it needs `net:advisories.internal`; the
    person asking for a security review does not.

    Kept in the LRD extension rather than on the A2A skill, because A2A's
    `AgentSkill` has no field for it and `securityRequirements` means auth
    schemes, not capability tokens.
    """
    reach: dict[str, list[str]] = {}
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        ident = str(offer.get("id") or offer.get("name") or "").strip()
        needs = offer.get("needs")
        if isinstance(needs, str):
            needs = [n.strip() for n in needs.split(",")]
        tokens = [str(n).strip() for n in (needs or []) if str(n).strip()]
        if ident and tokens:
            reach[ident] = tokens
    return reach


def build_card(
    agent_id: str,
    description: str,
    fingerprint: str,
    public_key: str,
    version: str = "1.0.0",
    skills: list[dict[str, Any]] | None = None,
    capability_tokens: list[str] | None = None,
    executors: list[str] | None = None,
    lineage: dict[str, Any] | None = None,
    queue_depth: int = 0,
    ref: str = "",
    url: str = "",
    binding: str = GIT_BINDING,
    offer_needs: dict[str, list[str]] | None = None,
    input_modes: list[str] | None = None,
    output_modes: list[str] | None = None,
) -> dict[str, Any]:
    """Build this agent's card — an A2A AgentCard, valid against the v1.0 spec.

    Publishing the same document A2A would serve means an instance that later
    *should* be reachable needs no new format: the file goes behind a host
    unchanged. That claim only holds if the document actually validates, so
    every REQUIRED member is present — including `supportedInterfaces`, which
    is what says where this agent is reached and over what binding.

    `skills` here are **offers**: the focused set of behaviours this instance
    is willing to be sent, which the spec defines as "a more focused set of
    behaviors that the agent is likely to succeed at". They are deliberately
    not this instance's SKILL.md files. Those are context loaded into its own
    executor and get *finer* as it learns; a card has to stay coarse to stay
    routable, so mapping one onto the other makes the card worse every time
    the instance improves. Know-how a peer wants is copied (`fleet adopt`);
    a card is for work a peer cannot do itself.

    Note the three senses of "capability" now in play: A2A's `capabilities`
    describes protocol features, `skills` is what this agent will take on, and
    the extension's `capability_tokens` say what it can reach (`core.capability`).

    The card carries no timestamp: it is a pure function of what this instance
    currently is, so a byte comparison answers "did anything change?" and the
    commit that publishes it is the timestamp. Without that, a card rebuilt
    every poll would differ every poll and the ref would grow forever. Evidence
    moves too fast to live here and goes in `LEDGER_FILE` instead.
    """
    return {
        "name": agent_id,
        "description": description,
        "version": version,
        "supportedInterfaces": [
            {
                "url": url or ref,
                "protocolBinding": binding,
                "protocolVersion": A2A_VERSION,
            }
        ],
        "defaultInputModes": list(input_modes or ["text/plain"]),
        "defaultOutputModes": list(output_modes or ["text/plain"]),
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extensions": [
                {
                    "uri": LRD_EXTENSION_URI,
                    "description": (
                        "LRD fleet federation over git: signing identity, capability "
                        "tokens, executor profiles, lineage and queue depth."
                    ),
                    "required": False,
                    "params": {
                        "fingerprint": fingerprint,
                        "public_key": public_key,
                        "capability_tokens": capability_tokens or [],
                        # Which reach each offer depends on — the join between
                        # "what I will take on" and "what I can get to".
                        "offer_needs": offer_needs or {},
                        "executors": executors or [],
                        "lineage": lineage or {},
                        "queue_depth": queue_depth,
                        "ref": ref,
                    },
                }
            ],
        },
        "skills": skills or [],
    }


def _message_at(files: dict[str, str], message_id: str) -> FleetMessage | None:
    """The message a tree holds under `outbox/<id>`, or None."""
    raw = files.get(f"{OUTBOX}/{message_id}.json")
    if raw is None:
        return None
    try:
        return FleetMessage.from_dict(json.loads(raw))
    except (json.JSONDecodeError, TypeError, ValueError, OverflowError, AttributeError):
        return FleetMessage(task_id=message_id, to="", goal="")  # unreadable: still taken


class Fleet:
    """This agent's view of the fleet: its own tree, and its peers'.

    Everything that gives a tree meaning lives here: the card and its
    signature, the signature over the whole tree, what each file is, and how
    a change is applied. Where trees are stored is the transport's business
    (`federation/transport.py`), so this class is the same for every backend.
    """

    def __init__(
        self,
        data_path: str | Path,
        config: FleetConfig,
        agent_id: str,
        key_path: str | Path | None = None,
        transport: FleetTransport | None = None,
    ):
        """Initialize.

        Args:
            data_path: Instance data directory.
            config: Remote, namespace and poll interval.
            agent_id: This agent's id, the tree it owns.
            key_path: Private key that signs the card and the tree; unsigned without it.
            transport: Where trees live; chosen from `config.remote` when omitted.
        """
        self.data_path = Path(data_path)
        self.config = config
        self.agent_id = agent_id
        self.key_path = Path(key_path) if key_path else None
        self.transport = transport or transport_for(
            config.remote, self.data_path, agent_id, config.namespace
        )
        #: (agent, version) → (signed, bound, intact). Three `ssh-keygen`
        #: runs per peer per cycle otherwise, for trees that rarely change.
        self._checked: dict[tuple[str, str], tuple[bool, bool, bool]] = {}

    @property
    def address(self) -> str:
        """Where this agent's tree is, as the card names it."""
        return self.transport.address

    # --- reading ----------------------------------------------------------

    def state(self) -> dict[str, str]:
        """This agent's published tree: path → content, from the local mirror.

        A copy: callers mutate what they get back.
        """
        return dict(self.transport.own().tree)

    def accepted_ids(self) -> set[str]:
        """Peer task ids this agent has already taken on.

        The record lives in the published tree rather than in the workspace,
        so a wiped workspace cannot cause a peer's task to be imported twice.
        """
        return {Path(path).stem for path in self.state() if path.startswith(f"{ACCEPTED}/")}

    def acceptance(self, peer_task_id: str) -> dict[str, Any]:
        """The acceptance record for a peer's task, if any."""
        raw = self.state().get(f"{ACCEPTED}/{peer_task_id}.json", "")
        try:
            return dict(json.loads(raw)) if raw else {}
        except json.JSONDecodeError:
            return {}

    def fetch(self) -> Result[list[Peer]]:
        """Refresh every tree from the remote, then read the peers. Outbound only.

        In a confined run, only read them: the mirror is the daemon's to
        write, and its sync keeps it current.
        """
        from lrd.core import outbox

        if outbox.confined():
            return Result.ok(self.peers())
        refreshed = self.transport.refresh()
        if not refreshed.success:
            return Result.fail(refreshed.error or "fleet unavailable")
        return Result.ok(self.peers())

    def peers(self) -> list[Peer]:
        """Peers in the local mirror, read and verified. Never the network."""
        return [
            self._read_peer(agent_id, snap) for agent_id, snap in self.transport.peers().items()
        ]

    def _read_peer(self, agent_id: str, snap: Snapshot) -> Peer:
        tree = snap.tree
        peer = Peer(agent_id=agent_id)

        try:
            peer.card = dict(json.loads(tree.get(CARD_FILE, "")))
        except (json.JSONDecodeError, TypeError, ValueError):
            return peer  # unreadable card: unverified, no messages trusted

        key = (agent_id, snap.version)
        if key not in self._checked or not snap.version:
            signed, bound = self._check_card(tree.get(CARD_FILE, ""), tree.get(SIG_FILE, ""), peer)
            intact = signed and bound and self._check_state(agent_id, tree, peer.public_key)
            self._checked[key] = (signed, bound, intact)
        peer.signed, peer.bound, peer.intact = self._checked[key]

        # The ledger sits outside the card's signature on purpose: it changes
        # with every task, and re-signing the card that often would defeat the
        # byte comparison that keeps the card stable. `state.sig` covers it.
        # It is a claim either way: a signature never made a self-report true.
        try:
            parsed = json.loads(tree.get(LEDGER_FILE, ""))
            peer.ledger = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            peer.ledger = {}

        for path, raw in tree.items():
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue  # a peer's file is input: one bad file must not stop the fleet loop
            try:
                if path.startswith(f"{OUTBOX}/"):
                    peer.outbox.append(FleetMessage.from_dict(data))
                elif path.startswith(f"{ACCEPTED}/"):
                    peer.accepted.append(data)
                elif path.startswith(f"{DECLINED}/"):
                    peer.declines.append(data)
                elif path.startswith(f"{RESULTS}/"):
                    peer.results.append(FleetResult.from_dict(data))
            except (TypeError, ValueError, OverflowError):
                continue
        peer.skills = {p: c for p, c in tree.items() if p.startswith(f"{SKILLS}/")}
        peer.procedures = {p: c for p, c in tree.items() if p.startswith(f"{PROCEDURES}/")}
        peer.roster = tree.get(ROSTER_FILE, "")
        peer.roster_sig = tree.get(ROSTER_SIG_FILE, "")
        return peer

    @staticmethod
    def _check_card(card_raw: str, signature: str, peer: Peer) -> tuple[bool, bool]:
        """(signed, bound): see Peer.verified for why both are needed."""
        from lrd.identity.signing import fingerprint_of_public_key, verify_signature

        public_key, claimed = peer.public_key, peer.fingerprint
        if not (card_raw and signature and public_key and claimed):
            return False, False
        bound = fingerprint_of_public_key(public_key) == claimed
        try:
            signed = verify_signature(card_raw.encode(), signature.encode(), public_key)
        except Exception:
            signed = False
        return signed, bound

    @staticmethod
    def _check_state(agent_id: str, tree: dict[str, str], public_key: str) -> bool:
        """Whether `state.sig` covers this exact tree, under this agent's name."""
        from lrd.identity.signing import verify_signature

        signature = tree.get(STATE_SIG_FILE, "")
        if not signature:
            return False
        try:
            return verify_signature(
                state_payload(agent_id, tree),
                signature.encode(),
                public_key,
                namespace=STATE_NAMESPACE,
            )
        except Exception:
            return False

    # --- writing ----------------------------------------------------------

    def publish(
        self,
        card: dict[str, Any] | None = None,
        outbox: list[FleetMessage] | None = None,
        accepted: list[dict[str, Any]] | None = None,
        declined: list[dict[str, Any]] | None = None,
        results: list[FleetResult] | None = None,
        drop: list[str] | None = None,
        skills: dict[str, str] | None = None,
        procedures: dict[str, str] | None = None,
        extra: dict[str, str] | None = None,
    ) -> Result[str]:
        """Apply a change to this agent's tree and publish it. One write.

        Args:
            card: Replaces the published card (re-signed).
            outbox: Messages to send.
            accepted: Acceptance records — ``{task_id, local_task_id, from}``.
            declined: Refusal records — ``{task_id, from, reason, at}``, where
                `from` names the sender, as in an acceptance. Published so the
                sender can re-address the work rather than wait for it.
            results: Outcomes for peers' work.
            drop: Tree paths to remove (pruning consumed messages).
            skills: Skills to publish, as path → content under ``skills/``.
            procedures: Reusable knowledge to publish, as id → content under
                ``procedures/``. Replaces what was there, so a retracted
                procedure disappears rather than lingering.
            extra: Verbatim path → content, for authority documents.

        Returns:
            The new version.
        """
        card_text = json.dumps(card, indent=2, sort_keys=True) if card is not None else None
        card_sig = self._sign(card_text) if card_text is not None else ""

        def apply(base: dict[str, str]) -> dict[str, str]:
            files = dict(base)
            if card_text is not None:
                files[CARD_FILE] = card_text
                if card_sig:
                    files[SIG_FILE] = card_sig
                else:
                    files.pop(SIG_FILE, None)  # never leave a stale signature
            for message in outbox or []:
                files[f"{OUTBOX}/{message.task_id}.json"] = json.dumps(message.to_dict(), indent=2)
            for record in accepted or []:
                files[f"{ACCEPTED}/{record['task_id']}.json"] = json.dumps(record, indent=2)
            for record in declined or []:
                files[f"{DECLINED}/{record['task_id']}.json"] = json.dumps(record, indent=2)
            for result in results or []:
                files[f"{RESULTS}/{result.task_id}.json"] = json.dumps(result.to_dict(), indent=2)
            for path, content in (skills or {}).items():
                files[path if path.startswith(f"{SKILLS}/") else f"{SKILLS}/{path}"] = content
            if procedures is not None:
                # Replaced wholesale, not merged: a procedure the instance has
                # retracted or renamed must stop being offered to the fleet,
                # and a merge would leave the old copy on the wire for ever.
                files = {k: v for k, v in files.items() if not k.startswith(f"{PROCEDURES}/")}
                for name, content in procedures.items():
                    key = name if name.startswith(f"{PROCEDURES}/") else f"{PROCEDURES}/{name}"
                    files[key] = content
            files.update(extra or {})
            for path in drop or []:
                files.pop(path, None)
            return files

        changed = []
        if card is not None:
            changed.append("card")
        for label, items in (
            ("sent", outbox),
            ("accepted", accepted),
            ("declined", declined),
            ("results", results),
            ("procedures", procedures),
        ):
            if items:
                changed.append(f"{len(items)} {label}")
        if extra:
            changed.append("roster" if ROSTER_FILE in extra else "state")
        if drop:
            changed.append(f"pruned {len(drop)}")
        return self._write(apply, ", ".join(changed))

    def _write(self, apply: Any, summary: str) -> Result[str]:
        """Apply `apply` to the tree the remote holds, seal it, and write it.

        Only this agent writes its tree, so a conflict means the mirror is
        behind (a wiped workspace, a second machine). The change is then
        re-applied to what the remote holds, which keeps a `drop` dropped,
        rather than overlaying the whole stale tree on it.
        """
        if not self.config.remote:
            return Result.fail(NO_REMOTE)
        written = None
        for attempt in range(2):
            if attempt:
                refreshed = self.transport.refresh()
                if not refreshed.success:
                    return Result.fail(refreshed.error or "fleet unavailable")
            base = self.transport.own()
            files = apply(base.tree)
            files.pop(STATE_SIG_FILE, None)
            if not files:
                return Result.fail("nothing to publish")
            self._seal(files)
            written = self.transport.write_own(files, base.version, summary)
            if written.ok:
                return Result.ok(written.version)
            if not written.conflict:
                break
        error = written.error if written else ""
        return Result.fail(
            f"fleet push rejected: {error}" if written and written.conflict else error
        )

    def _seal(self, files: dict[str, str]) -> None:
        """Sign the whole tree, so no file in it can be changed or moved unnoticed."""
        if not self.key_path or not self.key_path.exists():
            return  # unsigned: peers will not act on it
        from lrd.identity.signing import sign_data

        try:
            files[STATE_SIG_FILE] = sign_data(
                state_payload(self.agent_id, files), self.key_path, namespace=STATE_NAMESPACE
            ).decode()
        except Exception:
            files.pop(STATE_SIG_FILE, None)

    def _sign(self, payload: str) -> str:
        if not self.key_path or not self.key_path.exists():
            return ""
        from lrd.identity.signing import sign_data

        try:
            return sign_data(payload.encode(), self.key_path).decode()
        except Exception:
            return ""

    def publish_roster(self, roster_json: str) -> Result[str]:
        """Publish a signed membership roster in this agent's own ref.

        Signed separately from the card, so write access to the remote is not
        enough to admit a member.
        """
        signature = self._sign(roster_json)
        if not signature:
            return Result.fail("cannot sign the roster without a private key")
        return self.publish(extra={ROSTER_FILE: roster_json, ROSTER_SIG_FILE: signature})

    def card_changed(self, card: dict[str, Any]) -> bool:
        """Whether this card differs from the one already published.

        Capability drifts — a tool gets installed, a skill is imported, the
        queue drains — so the card has to be rebuilt often and published
        rarely. `git log -p <ref> -- card.json` is then a readable history of
        what this agent gained and lost, with no extra machinery.
        """
        return json.dumps(card, indent=2, sort_keys=True) != self.state().get(CARD_FILE, "")

    def ledger_changed(self, ledger: dict[str, Any]) -> bool:
        """Whether this evidence differs from what is already published.

        Same reasoning as `card_changed`, applied to the faster-moving half:
        the ledger is rebuilt every cycle and pushed only when a number
        actually moved, so an idle instance adds no commits.
        """
        return json.dumps(ledger, indent=2, sort_keys=True) != self.state().get(LEDGER_FILE, "")

    def own_roster(self) -> str:
        """The roster this agent publishes, if it is an authority."""
        return self.state().get(ROSTER_FILE, "")

    def send(
        self, message: FleetMessage, origin_depth: int = 0, taken: Iterable[str] = ()
    ) -> Result[str]:
        """Address work to a peer by adding it to this agent's outbox.

        The same goal to the same peer is sent once. `lrd fleet send` builds
        its task id from a second-resolution timestamp, so an agent that calls
        it in a loop — which one did, nine times in two minutes — produces a
        fresh id every call and the recipient imports each as new work. The
        sender is asking the same question repeatedly; the peer has no way to
        know that, and answers it repeatedly.

        Re-addressing is unaffected: it sends to a *different* peer, which is
        a different question. A genuine re-ask after an answer is unaffected
        too, because closing the work drops it from the outbox.

        The id is settled inside the write, against the tree being written:
        if `outbox/<id>` already holds other work, or the id is in `taken`
        (ids the board has used), the next free `<task>~n` is used. A mirror
        rolled back by a concurrent fetch, or a write re-applied after a
        rejected push, then cannot put a second message under the first's id.

        Returns:
            The id the message was sent under.
        """
        message.from_id = message.from_id or self.agent_id
        message.depth = origin_depth + 1
        if message.depth > self.config.max_depth:
            return Result.fail(
                f"delegation depth {message.depth} is over this instance's max_depth"
                f" {self.config.max_depth}: work imported from a peer is not sent on"
            )
        bad = check_meta(message.meta)
        if bad:
            return Result.fail(bad)
        for pending in self.outbox():
            if pending.to == message.to and pending.goal == message.goal:
                return Result.ok(pending.task_id)
        local, reserved = message.local_task, set(taken)

        def place(base: dict[str, str]) -> dict[str, str]:
            files, n, candidate = dict(base), 1, message.task_id
            while True:
                held = _message_at(files, candidate)
                if held is not None and held.to == message.to and held.goal == message.goal:
                    break  # this very message, already written by an earlier attempt
                if held is None and candidate not in reserved:
                    break
                n += 1
                candidate = f"{local}~{n}"
            message.task_id = candidate
            message.on_task = local if candidate != local else ""
            files[f"{OUTBOX}/{candidate}.json"] = json.dumps(message.to_dict(), indent=2)
            return files

        written = self._write(place, "1 sent")
        return Result.ok(message.task_id) if written.success else written

    def answer_for(self, task_id: str, peers: list[Peer] | None = None) -> FleetResult | None:
        """The peer's result for work this agent addressed under `task_id`.

        The one question an agent that has just delegated needs answered, and
        until now it had to walk every peer's `results/` itself. Agents wrote
        themselves patterns to do it — `fleet-result-retrieval`, "retrieve
        delegated fleet results from the local git remote" — which is a sign
        the CLI was missing a verb, not that they were being clever.

        Args:
            task_id: The id the work was addressed under.
            peers: Already-fetched peers, to avoid a second network round.

        Returns:
            The result, or None while nobody has answered.
        """
        if peers is None:
            fetched = self.fetch()
            peers = fetched.value or [] if fetched.success else self.peers()
        for peer in peers:
            if not peer.verified:
                continue
            for outcome in peer.results:
                if outcome.task_id == task_id:
                    return outcome
        return None

    def outbox(self) -> list[FleetMessage]:
        """Work this agent has addressed to peers and not yet had closed."""
        sent = []
        for path, raw in self.state().items():
            if not path.startswith(f"{OUTBOX}/"):
                continue
            try:
                sent.append(FleetMessage.from_dict(json.loads(raw)))
            except (json.JSONDecodeError, TypeError, KeyError):
                continue
        return sent
