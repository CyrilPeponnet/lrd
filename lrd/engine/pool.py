"""Named executor profiles.

An instance can define several executors and pick between them per task.
A *profile* is a name, an adapter, its configuration, and a one-line
description of what it is good for — the description is what an LLM reads
when asked to choose (see lrd.engine.selection).

    executors:
      fast: {adapter: pi, model: haiku, description: "Cheap. Mechanical edits."}
      deep: {adapter: claude_code, model: sonnet, description: "Strong reasoning."}
      home: {adapter: pi, resolve: "lm resolve pi home", description: "Local qwen."}
    executor: deep      # default profile
    evaluator: fast     # profile used for scoring and judging

Everything that needs an executor — task execution, the evaluator, the
judge — refers to a profile by name, so a model is configured in exactly
one place. `resolve:` makes that place somebody else's: a command asked on
every run for the args and environment to add (see `Executor.launch`).
"""

import shlex
from dataclasses import dataclass, field
from typing import Any

from lrd.engine.base import Executor
from lrd.engine.executors import get_executor


@dataclass
class ExecutorProfile:
    """A named, configured executor."""

    name: str
    adapter: str
    description: str = ""
    config: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> "ExecutorProfile":
        """Parse one profile: adapter and description are keys, the rest is config."""
        config = {k: v for k, v in data.items() if k not in ("adapter", "description")}
        return cls(
            name=name,
            adapter=str(data.get("adapter", name)),
            description=str(data.get("description", "")),
            config=config,
        )

    def summary(self) -> str:
        """One line for humans and for the selection prompt."""
        model = self.config.get("model") or self.config.get("provider") or ""
        target = f" ({model})" if model else ""
        return f"{self.name}: {self.adapter}{target} — {self.description or 'no description'}"


class ExecutorPool:
    """The executors an instance can use, by name, instantiated on demand."""

    def __init__(
        self,
        profiles: dict[str, ExecutorProfile],
        default: str,
        sandbox: list[str] | None = None,
    ):
        if not profiles:
            raise ValueError("an executor pool needs at least one profile")
        self.profiles = profiles
        self.default = default if default in profiles else next(iter(profiles))
        self._instances: dict[tuple[str, tuple[str, ...] | None], Executor] = {}
        self._registered: dict[str, Executor] = {}
        # One confinement for the whole instance, not one per profile. A
        # profile that carried its own would lose it the moment somebody
        # switched its adapter, which is how it was lost once already.
        self.sandbox = list(sandbox or [])
        #: The instance's signing key, passed to every executor it builds so
        #: a task's commits are attributable to the agent that made them.
        self.signing_key: str = ""

    @classmethod
    def from_config(
        cls,
        executors: dict[str, Any] | None,
        executor: str = "",
        executor_config: dict[str, Any] | None = None,
        sandbox: list[str] | None = None,
    ) -> "ExecutorPool":
        """Build a pool from a daemon config.

        With ``executors`` set, ``executor`` names the default *profile*.
        Without it, the older single-executor form is used: ``executor``
        names an *adapter* and ``executor_config`` is its configuration.

        Args:
            executors: Profile name -> profile dict.
            executor: Default profile name (or adapter, in the older form).
            executor_config: Adapter config for the older form.

        Returns:
            The pool.
        """
        if executors:
            profiles = {
                name: ExecutorProfile.from_dict(name, data or {})
                for name, data in executors.items()
            }
            return cls(profiles, executor or next(iter(profiles)), sandbox=sandbox)

        adapter = executor or "claude_code"
        profile = ExecutorProfile(name=adapter, adapter=adapter, config=dict(executor_config or {}))
        return cls({adapter: profile}, adapter, sandbox=sandbox)

    def get(self, name: str | None = None, sandbox: list[str] | None = None) -> Executor:
        """The executor for a profile (default when name is None/unknown).

        `sandbox` overrides this pool's wrapper for one task: what a task may
        write depends on the directory it works in (`sandbox.git_grants`).
        Such an executor is built fresh and never cached. Instances are shared
        and tasks run concurrently, so setting `executor.sandbox` on a cached
        one would hand one task's confinement to whichever ran beside it, and
        caching one per task would keep every task's executor forever.
        """
        key = name if name in self.profiles else self.default
        cache_key = (key, None)
        if sandbox is not None:
            return self._build(key, sandbox)
        if cache_key not in self._instances:
            self._instances[cache_key] = self._build(key, self.sandbox)
        return self._instances[cache_key]

    def _build(self, key: str, sandbox: list[str]) -> Executor:
        if key in self._registered:
            # Made by the caller, so not remade here: a copy, confined.
            import copy

            made = copy.copy(self._registered[key])
            made.sandbox = list(sandbox)
            return made
        profile = self.profiles[key]
        config = dict(profile.config)
        resolve = config.pop("resolve", None) or []
        executor = get_executor(profile.adapter, **config)
        executor.resolve = shlex.split(resolve) if isinstance(resolve, str) else list(resolve)
        executor.sandbox = list(sandbox)
        executor.signing_key = self.signing_key
        return executor

    def register(self, name: str, executor: Executor, description: str = "") -> None:
        """Add a ready-made executor under a profile name.

        For callers that build an executor themselves — embedders supplying a
        configured client, and tests substituting a fake — instead of having
        the pool construct one from a registry entry.
        """
        self.profiles[name] = ExecutorProfile(
            name=name, adapter=executor.name, description=description
        )
        self._instances[(name, None)] = executor
        self._registered[name] = executor

    def resolve(self, name: str | None) -> str:
        """The profile name that would actually be used."""
        return name if name in self.profiles else self.default

    def adapters(self) -> dict[str, str]:
        """Profile name -> adapter, for detection and reporting."""
        return {name: p.adapter for name, p in self.profiles.items()}

    def describe(self) -> str:
        """All profiles, one per line — the menu an LLM chooses from."""
        return "\n".join(f"- {p.summary()}" for p in self.profiles.values())

    def names(self) -> list[str]:
        return list(self.profiles)

    def __contains__(self, name: object) -> bool:
        return name in self.profiles

    def __len__(self) -> int:
        return len(self.profiles)
