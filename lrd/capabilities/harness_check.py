"""Will the executor actually load this harness? Checked before it takes traffic.

Every gate after this one — replay, the paired canary, the judge — measures a
harness by running it. None of them can see a change the executor never loaded,
and several shapes are dropped **with no error at all**: a SKILL.md whose
frontmatter does not parse (`load_skills` skips it), one with no
`description:` or whose `name:` differs from its directory (pi and Claude Code
drop those at load), an `agent.md` that does not parse (the arm falls back to
the live persona, so the pair compares the baseline with itself). An
experiment built on one of those passes every gate as "no effect" and costs
forty-seven paired goals to say so.

So a proposal is checked the way Harness² checks its candidates
(google-research/harness2, `core/tree.validate`): every problem in one
message, in words the proposer can act on, and handed back as the gate's
feedback for a retry. The proposal task carries `lrd evolution check <name>`
as its verifier, which makes the existing gate loop the retry loop.

Only problems the branch **introduced** count: each check runs on the branch
and on its base, and a problem present on both is the base's, not the
proposal's to fix.
"""

from __future__ import annotations

import re
from pathlib import Path

#: The Agent Skills standard's frontmatter, the only top-level keys compliant
#: harnesses accept (see `skills._SPEC_FIELDS`).
SKILL_FIELDS = frozenset(
    {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
)

#: Characters of harness-owned text in every prompt: the persona and the
#: skills index. The core prompt and memory are not the harness's (memory has
#: its own budget). Prefill is what LRD pays for — the memory map was 89% of
#: every prompt once — and nothing else caps what an evolution may add here.
#: About three times what a lab instance carries (1,188–1,444 measured).
#: A branch over the cap is refused only when it also grew: one that is
#: already over may still shrink. "If you add some, cut some."
ALWAYS_ON_MAX = 4000

#: Directories whose Python a branch ships and something will import or run.
_CODE_DIRS = ("skills", "tools", "policies")

#: `scripts/x.py` inside a skill: the Agent Skills layout for code a skill
#: ships, resolved against the skill's own directory. Only `scripts/` — a
#: skill also quotes commands meant for a target repo (`tools/x.py` in an
#: example verifier), and those are not the skill's to ship.
_SKILL_REF = re.compile(r"(?<![\w/.{}-])(scripts/[\w./-]+\.\w+)")
#: `{harness}/tools/x.ts` in agent.md, resolved against the data dir.
_HARNESS_REF = re.compile(r"\{harness\}/([\w./-]+)")


def _split(text: str) -> tuple[dict[str, object] | None, str]:
    """Frontmatter and body; `(None, error)` when the frontmatter does not parse."""
    import yaml

    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, "frontmatter is not closed with `---`"
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError as exc:
        return None, f"frontmatter is not valid YAML: {str(exc).splitlines()[0]}"
    if not isinstance(meta, dict):
        return None, "frontmatter is not a mapping"
    return meta, parts[2]


def _skill_problems(data_dir: Path) -> list[str]:
    out: list[str] = []
    skills = data_dir / "skills"
    if not skills.is_dir():
        return out
    for path in sorted(skills.rglob("SKILL.md")):
        rel = path.relative_to(data_dir).as_posix()
        meta, body = _split(path.read_text(encoding="utf-8", errors="replace"))
        if meta is None:
            out.append(f"{rel}: {body} — the skill is skipped at load, silently")
            continue
        if not str(meta.get("description") or "").strip():
            out.append(
                f"{rel} needs a `description:` in its frontmatter — without one the "
                "executor drops the skill at load, silently"
            )
        name = meta.get("name")
        if name is not None and str(name) != path.parent.name:
            out.append(
                f"{rel} has `name: {name}` in a directory named `{path.parent.name}` — "
                "they must match, or the executor drops the skill at load"
            )
        extra = sorted(set(meta) - SKILL_FIELDS)
        if extra:
            out.append(
                f"{rel} has top-level frontmatter keys {', '.join(extra)}; compliant "
                "executors reject the skill for them. Move them under `metadata:` "
                "(LRD's own: `lrd-triggers`, `lrd-requires`, `lrd-needs`)"
            )
        for ref in sorted(set(_SKILL_REF.findall(body))):
            if not (path.parent / ref).exists():
                out.append(f"{rel} refers to `{ref}`, which is not in the skill's directory")
    return out


def _persona_problems(data_dir: Path) -> list[str]:
    agent = data_dir / "agent.md"
    if not agent.exists():
        return ["agent.md is missing"]
    try:
        from lrd.identity.agent import load_agent

        load_agent(agent)
    except Exception as exc:
        return [
            f"agent.md does not load ({type(exc).__name__}: {str(exc)[:160]}) — an arm "
            "on this branch would run the live persona, so it would measure nothing"
        ]
    text = agent.read_text(encoding="utf-8", errors="replace")
    return [
        f"agent.md refers to `{{harness}}/{ref}`, which is not in the harness"
        for ref in sorted(set(_HARNESS_REF.findall(text)))
        if not (data_dir / ref).exists()
    ]


def _code_problems(data_dir: Path) -> list[str]:
    out: list[str] = []
    for name in _CODE_DIRS:
        root = data_dir / name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                compile(path.read_text(encoding="utf-8", errors="replace"), str(path), "exec")
            except (SyntaxError, ValueError) as exc:
                line = f" (line {exc.lineno})" if isinstance(exc, SyntaxError) else ""
                msg = exc.msg if isinstance(exc, SyntaxError) else str(exc)
                out.append(f"{path.relative_to(data_dir).as_posix()} does not compile: {msg}{line}")
    return out


def always_on_chars(data_dir: str | Path) -> int:
    """Characters of harness-owned text every run is given: persona + skills index.

    Built with the functions the prompt is built with, so it cannot drift from
    what the executor is actually sent.
    """
    data_dir = Path(data_dir)
    total = 0
    try:
        from lrd.core.system_prompt import build_persona_prompt
        from lrd.identity.agent import load_agent

        total += len(build_persona_prompt(load_agent(data_dir / "agent.md")))
    except Exception:
        pass  # reported by _persona_problems
    from lrd.capabilities.skills import load_skills

    total += sum(len(f"- {s.name}: {s.description}\n") for s in load_skills(data_dir / "skills"))
    return total


def leaked_values(data_dir: str | Path, values: list[str]) -> list[str]:
    """Verifier literals that appear in the harness's text.

    `_execute_with_gate` shows a failed verifier's command to the executor, so
    a gate written `grep -q "4187" report.md` hands over the answer on the
    first retry. That is a per-run leak; this catches it becoming a permanent
    one — the literal written into a skill or the persona, where every later
    run reads it and every later gate passes for the wrong reason.
    """
    data_dir = Path(data_dir)
    texts: list[tuple[str, str]] = []
    for rel in ("agent.md",):
        if (data_dir / rel).exists():
            texts.append((rel, (data_dir / rel).read_text(encoding="utf-8", errors="replace")))
    for name in ("skills", "tools", "prompts", "policies"):
        root = data_dir / name
        if root.is_dir():
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                if "__pycache__" in path.parts:
                    continue
                try:
                    texts.append(
                        (path.relative_to(data_dir).as_posix(), path.read_text(encoding="utf-8"))
                    )
                except (UnicodeDecodeError, OSError):
                    continue
    out = []
    for value in sorted(set(values)):
        for rel, text in texts:
            if value in text:
                out.append(
                    f"{rel} contains {value!r}, a value a verifier checks for — a gate's "
                    "expected answer must not become part of the harness"
                )
    return out


def problems(data_dir: str | Path, values: list[str] | None = None) -> list[str]:
    """Everything wrong with the harness at `data_dir`, as actionable sentences."""
    data_dir = Path(data_dir)
    out = _persona_problems(data_dir) + _skill_problems(data_dir) + _code_problems(data_dir)
    return out + leaked_values(data_dir, values or [])


def introduced(
    branch_dir: str | Path,
    base_dir: str | Path | None,
    values: list[str] | None = None,
    always_on_max: int = ALWAYS_ON_MAX,
) -> list[str]:
    """The problems the branch at `branch_dir` has and its base does not."""
    found = problems(branch_dir, values)
    if base_dir is not None and Path(base_dir).exists():
        before = set(problems(base_dir, values))
        found = [p for p in found if p not in before]
    size = always_on_chars(branch_dir)
    base_size = always_on_chars(base_dir) if base_dir is not None else 0
    if size > always_on_max and size > base_size:
        found.append(
            f"persona + skill descriptions are {size:,} characters, over the "
            f"{always_on_max:,} cap (base: {base_size:,}). Every run pays for this text; "
            "if you add some, cut some — move detail from always-on text into a "
            "skill's body, which costs nothing until it is used"
        )
    return found
