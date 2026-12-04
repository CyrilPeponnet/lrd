"""Agent identity management.

An agent has a unique identity defined by its SSH keypair and
an evolving persona (traits, values, style, specialty).
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from lrd.core.frontmatter import load_node, save_node


@dataclass
class AgentIdentity:
    """Agent identity with metadata, keys, and persona.

    Persona fields evolve over time based on agent behavior:
    - traits: Big Five approximation (methodical, curious, etc.)
    - values: Core principles (verify_before_done, etc.)
    - style: Communication style (concise, technical, etc.)
    - specialty: Detected area of expertise
    - offers: Work this instance advertises to the fleet (A2A AgentSkill shape)
    """

    name: str
    fingerprint: str
    public_key: str
    created: datetime
    persona: str = ""
    capabilities: list[str] = field(default_factory=list)

    # Persona evolution fields
    traits: dict[str, float] = field(default_factory=dict)
    values: list[str] = field(default_factory=list)
    style: str = ""
    specialty: str = ""

    # What this instance is willing to be *sent*, in A2A `AgentSkill` shape:
    # id, name, description, tags, optional examples. Deliberately not the
    # instance's SKILL.md files — those are context for its own executor and
    # get finer as it learns, while this has to stay coarse to stay routable.
    # Empty falls back to one offer synthesised from `specialty`, so an
    # instance created with a role is discoverable without extra ceremony.
    offers: list[dict[str, Any]] = field(default_factory=list)

    # Tool policy, per executor adapter: extra arguments handed to that
    # adapter on every run, e.g. ``{"pi": ["--no-builtin-tools", "-e", "x.ts"]}``.
    # It lives here, in the file an evolution branch carries, because which
    # tools an executor may use is the strongest lever a harness has and it
    # was the one evolution could not touch. Measured: an instance diagnosed
    # its own defect from its runs — "issued the identical call at least 5
    # more times, each time narrating that it was stopping" — and the fix it
    # described was a tool-policy change. With policy in profile config the
    # only remedy open to it was a note to itself.
    tools: dict[str, list[str]] = field(default_factory=dict)

    # Additional metadata
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentIdentity":
        """Create from dictionary."""
        return cls(
            name=data.get("name", "unknown"),
            fingerprint=data.get("fingerprint", ""),
            public_key=data.get("public_key", ""),
            created=(
                datetime.fromisoformat(data["created"])
                if isinstance(data.get("created"), str)
                else data.get("created", datetime.now())
            ),
            persona=data.get("persona", ""),
            capabilities=data.get("capabilities", []),
            traits=data.get("traits", {}),
            values=data.get("values", []),
            style=data.get("style", ""),
            specialty=data.get("specialty", ""),
            offers=list(data.get("offers") or []),
            tools=_tool_policy(data.get("tools")),
            metadata=data.get("metadata", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        result: dict[str, Any] = {
            "name": self.name,
            "fingerprint": self.fingerprint,
            "public_key": self.public_key,
            "created": self.created.isoformat(),
            "persona": self.persona,
            "capabilities": self.capabilities,
        }

        # Add persona fields if set
        if self.traits:
            result["traits"] = self.traits
        if self.values:
            result["values"] = self.values
        if self.style:
            result["style"] = self.style
        if self.specialty:
            result["specialty"] = self.specialty
        if self.offers:
            result["offers"] = self.offers
        if self.tools:
            result["tools"] = self.tools

        # Add remaining metadata
        if self.metadata:
            result["metadata"] = self.metadata

        return result


def load_agent(path: str | Path) -> AgentIdentity:
    """Load agent identity from markdown file.

    Args:
        path: Path to agent.md file.

    Returns:
        AgentIdentity instance.

    Raises:
        FileNotFoundError: If agent file doesn't exist.
    """
    metadata, content = load_node(path)

    # Reserved keys are stored as direct fields, not in metadata
    reserved_keys = {
        "name",
        "fingerprint",
        "public_key",
        "created",
        "capabilities",
        "traits",
        "values",
        "style",
        "specialty",
        "offers",
        "tools",
    }
    extra_metadata = {k: v for k, v in metadata.items() if k not in reserved_keys}

    return AgentIdentity(
        name=metadata.get("name", "unknown"),
        fingerprint=metadata.get("fingerprint", ""),
        public_key=metadata.get("public_key", ""),
        created=(
            datetime.fromisoformat(metadata["created"])
            if isinstance(metadata.get("created"), str)
            else datetime.now()
        ),
        persona=content.strip(),
        capabilities=metadata.get("capabilities", []),
        traits=metadata.get("traits", {}),
        values=metadata.get("values", []),
        style=metadata.get("style", ""),
        specialty=metadata.get("specialty", ""),
        offers=list(metadata.get("offers") or []),
        tools=_tool_policy(metadata.get("tools")),
        metadata=extra_metadata,
    )


def save_agent(agent: AgentIdentity, path: str | Path) -> None:
    """Save agent identity to markdown file.

    Args:
        agent: Agent identity to save.
        path: Path to save to.
    """
    metadata: dict[str, Any] = {
        "name": agent.name,
        "fingerprint": agent.fingerprint,
        "public_key": agent.public_key,
        "created": agent.created.isoformat(),
        "capabilities": agent.capabilities,
    }

    # Add persona fields if set
    if agent.traits:
        metadata["traits"] = agent.traits
    if agent.values:
        metadata["values"] = agent.values
    if agent.style:
        metadata["style"] = agent.style
    if agent.specialty:
        metadata["specialty"] = agent.specialty
    if agent.offers:
        metadata["offers"] = agent.offers
    if agent.tools:
        metadata["tools"] = agent.tools

    # Add remaining metadata
    metadata.update(agent.metadata)

    save_node(path, metadata, agent.persona)


def create_agent(
    name: str,
    data_path: str | Path,
    persona: str = "",
    capabilities: list[str] | None = None,
    traits: dict[str, float] | None = None,
    values: list[str] | None = None,
    style: str = "",
    specialty: str = "",
    offers: list[dict[str, Any]] | None = None,
) -> AgentIdentity:
    """Create a new agent with generated keys.

    Args:
        name: Agent name.
        data_path: Base data directory.
        persona: Agent persona/system prompt.
        capabilities: List of capability names.
        traits: Initial trait values.
        values: Initial values.
        style: Communication style.
        specialty: Area of specialty.
        offers: Work this instance advertises to the fleet, in A2A
            `AgentSkill` shape. Seeded from the role, because a fresh instance
            has no track record and still has to be findable.

    Returns:
        New AgentIdentity.
    """
    from lrd.identity.signing import fingerprint, generate_keypair

    data_path = Path(data_path)
    keys_path = data_path / "private" / "keys"
    keys_path.mkdir(parents=True, exist_ok=True)

    key_path = keys_path / f"{name}_ed25519"

    # Generate keypair
    public_key = generate_keypair(key_path)
    fp = fingerprint(key_path)

    agent = AgentIdentity(
        name=name,
        fingerprint=fp,
        public_key=public_key,
        created=datetime.now(),
        persona=persona or f"I am {name}, an LRD agent.",
        capabilities=capabilities or [],
        traits=traits or {},
        values=values or [],
        style=style,
        specialty=specialty,
        offers=list(offers or []),
    )

    # Save agent file
    agent_path = data_path / "agent.md"
    save_agent(agent, agent_path)

    return agent


def _tool_policy(raw: Any) -> dict[str, list[str]]:
    """A tool policy as written in agent.md, or nothing.

    Tolerant on read: a malformed entry is dropped rather than failing the
    load, because agent.md is a file evolution edits and a branch that wrote
    nonsense here should lose its experiment, not stop the daemon starting.
    """
    if not isinstance(raw, dict):
        return {}
    return {
        str(adapter): [str(a) for a in args]
        for adapter, args in raw.items()
        if isinstance(args, list)
    }


def harness_tool_args(harness_dir: str | Path, adapter: str) -> list[str]:
    """Extra executor arguments a harness's agent.md asks for, for one adapter.

    `{harness}` in an argument expands to the harness directory itself, so a
    harness can ship its own tool code — `-e {harness}/tools/x.ts` — and an
    evolution branch can change that code the way it changes a skill. Without
    it a tool had to live at an absolute path outside the harness, which no
    branch carries: the instance could change *which* tool it loads but never
    *what the tool does*, and the executor runs from the task's directory, so
    a relative path would point at nothing.
    """
    path = Path(harness_dir) / "agent.md"
    if not path.exists():
        return []
    try:
        args = load_agent(path).tools.get(adapter, [])
    except Exception:  # a broken persona file is not a reason to fail a run
        return []
    root = str(Path(harness_dir).resolve())
    return [a.replace("{harness}", root) for a in args]


def _flag_values(args: list[str], *flags: str) -> list[str] | None:
    """Values given to any of `flags` (`--f a,b`, `--f a b`, `--f=a`), or None."""
    found: list[str] | None = None
    for i, arg in enumerate(args):
        name, eq, inline = arg.partition("=")
        if name not in flags:
            continue
        found = found or []
        if eq:
            found += inline.replace(",", " ").split()
            continue
        for value in args[i + 1 :]:
            if value.startswith("-"):
                break
            found += value.replace(",", " ").split()
    return found


def harness_has_shell(args: list[str], adapter: str) -> bool:
    """Whether an executor run with these tool arguments can run a command.

    The core prompt asks every run to commit and to save what it learned
    through `lrd memory`. A harness whose tool policy removes the shell makes
    both impossible, and the instruction does not go away by being impossible:
    a run with no shell, told to commit, kept calling the tools it did have
    after its answer was recorded — 12 runs in 15, diagnosed by the instance
    itself. Reading the flags is the only place that knows.
    """
    if adapter == "pi":
        allow = _flag_values(args, "--tools", "-t")
        if allow is not None:
            return "bash" in allow
        if "--no-tools" in args or "-nt" in args or "--no-builtin-tools" in args or "-nbt" in args:
            return False
        return "bash" not in (_flag_values(args, "--exclude-tools", "-xt") or [])
    if adapter == "claude_code":
        allow = _flag_values(args, "--tools")
        if allow is not None:
            return "Bash" in allow
        return "Bash" not in (_flag_values(args, "--disallowedTools", "--disallowed-tools") or [])
    return True
