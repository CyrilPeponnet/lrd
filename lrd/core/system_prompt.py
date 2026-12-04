"""System prompt construction for LRD agents.

Three layers, every one of them paid on every single run:
- Layer 1: Core (~1,400 tokens) - `templates/prompts/core_system.md`
- Layer 2: Persona (~500 tokens) - identity, traits, values, style
- Layer 3: Runtime (variable) - memory index, retrieved entries, skills index, context

Token budget: ~1,900 tokens base + runtime. Measure before quoting a figure
here: this said ~800 for a layer that was ~1,800, which is the sort of error
that makes a budget worse than no budget.
"""

from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lrd.identity.agent import AgentIdentity


@lru_cache(maxsize=2)
def _load_core_prompt(shell: bool) -> str:
    """Load the core prompt from template (cached, one per shell setting)."""
    from lrd.templates import load_prompt

    return load_prompt("core_system", shell=shell)


def get_core_prompt(shell: bool = True) -> str:
    """Get the core system prompt.

    Layer 1: Teaches WHAT the agent can do and HOW to ask for more.
    Loaded from lrd/templates/prompts/core_system.md.

    Args:
        shell: Whether the executor can run commands. Without one, the
            sections that are all `lrd` and `git` calls are left out.

    Returns:
        Core system prompt string.
    """
    return _load_core_prompt(shell)


def build_persona_prompt(agent: "AgentIdentity") -> str:
    """Build Layer 2 persona prompt from agent identity.

    Args:
        agent: Agent identity with persona fields.

    Returns:
        Persona prompt section (~500 tokens max).
    """
    parts = []

    # Name and specialty
    name = agent.name or "unnamed"

    if agent.specialty:
        parts.append(f"I am {name}, specializing in {agent.specialty}.")
    else:
        parts.append(f"I am {name}, an LRD agent.")

    # Traits (if present)
    if agent.traits:
        trait_strs = [
            f"{k}: {v:.1f}" if isinstance(v, float) else f"{k}: {v}"
            for k, v in agent.traits.items()
        ]
        parts.append(f"Traits: {', '.join(trait_strs)}")

    # Values (if present)
    if agent.values:
        parts.append(f"Values: {', '.join(agent.values)}")

    # Style (if present)
    if agent.style:
        parts.append(f"Style: {agent.style}")

    # Persona content (free-form description)
    if agent.persona and agent.persona.strip():
        persona_text = agent.persona.strip()
        if len(persona_text) > 500:
            persona_text = persona_text[:500] + "..."
        parts.append(f"\n{persona_text}")

    return "\n".join(parts)


def build_system_message(agent: "AgentIdentity", shell: bool = True) -> str:
    """Build complete system message (Layer 1 + Layer 2).

    Args:
        agent: Agent identity.
        shell: Whether the executor can run commands (see `get_core_prompt`).

    Returns:
        Complete system message for LLM system parameter.
    """
    persona = build_persona_prompt(agent)

    core_prompt = get_core_prompt(shell)
    return f"""{core_prompt}

---

# Identity
{persona}
"""
