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
        # One confinement for the whole instance, not one per profile. A
        # profile that carried its own would lose it the moment somebody
        # switched its adapter, which is how it was lost once already.
        self.sandbox = list(sandbox or [])
        #: The wrapper for work that may write the framework's `.git` — a
        #: repair task's worktree commits. Empty means "same as `sandbox`".
        self.sandbox_repair: list[str] = []
        #: The wrapper for evolution proposals, which commit their branch into
        #: the instance repository's `.git`. Empty means "same as `sandbox`".
        self.sandbox_evolution: list[str] = []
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

        `sandbox` overrides this pool's wrapper for one class of work. It is
        part of the cache key rather than a mutation, because instances are
        shared and tasks run concurrently — setting `executor.sandbox` per
        call would hand one task's confinement to whichever task was running
        beside it.

        What needs it: a **repair** task has to write the framework's `.git`
        to commit its branch, and an ordinary task has no business there.
        Measured with one wrapper for both: the sandbox correctly refused
        every edit to the framework's files — the executor tried `chmod +w`
        and `xattr` and got nowhere — and then committed to the framework's
        `main` anyway, because `git commit` needs only the index.
        """
        key = name if name in self.profiles else self.default
        cache_key = (key, tuple(sandbox) if sandbox is not None else None)
        if cache_key not in self._instances:
            profile = self.profiles[key]
            config = dict(profile.config)
            resolve = config.pop("resolve", None) or []
            executor = get_executor(profile.adapter, **config)
            executor.resolve = shlex.split(resolve) if isinstance(resolve, str) else list(resolve)
            executor.sandbox = list(self.sandbox if sandbox is None else sandbox)
            executor.signing_key = self.signing_key
            self._instances[cache_key] = executor
        return self._instances[cache_key]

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
