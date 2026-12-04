"""Every flag a shipped skill documents is a flag the CLI accepts.

This is the cheapest defect-finder in the repository and it needs no model,
no judge and no reproduction. Both defects planted in the self-repair
experiments would have been caught here in milliseconds:

- the memory skill documenting `--summary`/`--body` where `lrd memory create`
  requires `--description`/`--content`;
- `--content -` documented as reading stdin while only `append` honoured it.

The repair loop cannot cover this ground. It only sees what live traffic
exercises, and a broken command that nothing invokes is invisible to it —
measured: an instance answered a goal about its own memory by parsing the
files in bash, never touching the command that was broken.

It is also the shape the triage skill now tells a judge to prefer: test the
**relationship** between the documentation and the code, not one side of it,
so either side may move and the check still means what it meant.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[2] / "lrd" / "templates" / "skills"

#: Flags argparse adds itself, and the global ones every command inherits.
_IMPLICIT = {"-h", "--help", "--data-path", "--config"}

#: A fenced bash block. Skills document CLI calls and nothing else, by policy
#: (`test_skill_templates.py` enforces it), so every `lrd ...` line in one is
#: a claim about this CLI.
_BLOCK = re.compile(r"```(?:bash|sh|console)\n(.*?)```", re.S)


def _invocations(text: str) -> list[list[str]]:
    """Every `lrd ...` command a skill's bash blocks tell an agent to run."""
    out: list[list[str]] = []
    for block in _BLOCK.findall(text):
        # Join backslash continuations, then take one command per line.
        joined = re.sub(r"\\\n\s*", " ", block)
        for raw in joined.splitlines():
            line = raw.strip()
            if not line.startswith("lrd "):
                continue
            # Stop at a pipe, redirect or chain: what follows is not this
            # command's argument list.
            line = re.split(r"\s(?:\||>|>>|&&|\|\||;|<<)", line, maxsplit=1)[0]
            try:
                parts = shlex.split(line)
            except ValueError:
                continue  # an unbalanced quote in prose; not our business
            if len(parts) > 1:
                out.append(parts[1:])
    return out


def _registry():
    from lrd.cli.app import load_commands
    from lrd.cli.registry import REGISTRY

    load_commands()
    return REGISTRY


def _resolve(registry, words: list[str]):
    """The command those words name, and the arguments left over."""
    for depth in range(min(len(words), 4), 0, -1):
        path = tuple(words[:depth])
        if path in registry.commands:
            return registry.commands[path], words[depth:]
    return None, words


def _accepted(cmd) -> set[str]:
    flags = set(_IMPLICIT)
    for a in cmd.args:
        flags.update(a.flags)
    return flags


def _documented_calls():
    registry = _registry()
    for skill in sorted(SKILLS.rglob("SKILL.md")):
        for words in _invocations(skill.read_text()):
            yield skill, words, registry


class TestTheSkillsDescribeThisCLI:
    def test_there_are_documented_calls_to_check(self) -> None:
        """A parser that silently matches nothing would pass every test below."""
        calls = list(_documented_calls())
        assert len(calls) > 20, f"only found {len(calls)} documented lrd calls"

    def test_every_documented_command_exists(self) -> None:
        missing = []
        for skill, words, registry in _documented_calls():
            cmd, _ = _resolve(registry, words)
            if cmd is None:
                missing.append(f"{skill.parent.name}: lrd {' '.join(words)}")
        assert not missing, "skills document commands that do not exist:\n  " + "\n  ".join(missing)

    def test_every_documented_flag_is_accepted(self) -> None:
        """The planted defect, caught mechanically and in milliseconds."""
        wrong = []
        for skill, words, registry in _documented_calls():
            cmd, rest = _resolve(registry, words)
            if cmd is None:
                continue  # reported by the test above
            accepted = _accepted(cmd)
            for token in rest:
                if not token.startswith("--") or token == "--":
                    continue
                flag = token.split("=", 1)[0]
                if flag not in accepted:
                    wrong.append(
                        f"{skill.parent.name}: `lrd {' '.join(words[:len(words) - len(rest)])}` "
                        f"does not accept {flag}"
                    )
        assert not wrong, "skills document flags the CLI rejects:\n  " + "\n  ".join(wrong)


class TestTheCheckWouldHaveCaughtWhatItMissed:
    """A guard that cannot fail is a guard nobody can trust.

    Both cases below are the defects this file exists for, injected into the
    parser rather than into the shipped skills — the check has to go red on
    them or it is decoration.
    """

    def _wrong_flag_is_rejected(self, text: str) -> list[str]:
        registry = _registry()
        wrong = []
        for words in _invocations(text):
            cmd, rest = _resolve(registry, words)
            if cmd is None:
                wrong.append("no such command")
                continue
            accepted = _accepted(cmd)
            wrong += [t for t in rest if t.startswith("--") and t not in accepted]
        return wrong

    def test_a_flag_the_cli_rejects_is_reported(self) -> None:
        doc = """```bash
lrd memory add "Redis fronts Postgres" \\
  --file world/redis \\
  --summary "the flag the planted defect used" \\
  --body "Full markdown body..."
```"""
        assert self._wrong_flag_is_rejected(doc) == ["--summary", "--body"]

    def test_a_command_that_does_not_exist_is_reported(self) -> None:
        assert self._wrong_flag_is_rejected("```bash\nlrd memory prune --older-than 30d\n```") == [
            "no such command"
        ]

    def test_the_real_form_passes(self) -> None:
        doc = """```bash
lrd memory add "Redis fronts Postgres" \\
  --file world/redis \\
  --pin
```"""
        assert self._wrong_flag_is_rejected(doc) == []

    @pytest.mark.parametrize(
        "line,expected",
        [
            ("lrd bbs tasks list --json | jq .", ["bbs", "tasks", "list", "--json"]),
            ("lrd memory index > /tmp/x.md", ["memory", "index"]),
            ("lrd fleet sync && lrd fleet peers", ["fleet", "sync"]),
        ],
    )
    def test_a_pipeline_is_cut_at_the_command(self, line: str, expected: list[str]) -> None:
        """What follows a pipe or a chain is not this command's arguments."""
        assert _invocations(f"```bash\n{line}\n```") == [expected]
