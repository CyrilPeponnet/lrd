"""The shipped skills are the agent's instruction manual — validate them.

Skills are prose, so nothing else checks them: a renamed flag or a changed
signature drifts silently until an agent follows the instructions and fails.
These tests hold the skills to the same standard as the code they document.
"""

import argparse
import ast
import re
import shlex
from pathlib import Path

import pytest

import lrd
from lrd.__main__ import build_parser
from lrd.capabilities.skills import Skill

SKILLS_PATH = Path(lrd.__file__).parent / "templates" / "skills"
SKILL_FILES = sorted(SKILLS_PATH.rglob("*.md"))
IDS = [str(p.relative_to(SKILLS_PATH)) for p in SKILL_FILES]


def _fences(text: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", text, re.S)


def _lrd_commands(block: str) -> list[list[str]]:
    """Every `lrd ...` invocation in a shell block, as argv lists.

    Handles what the skills actually contain: line continuations, heredocs
    (`--content - <<'EOF'`), quoted arguments spanning lines, and commands
    chained after `cd ... &&`.
    """
    block = re.sub(r"<<-?'?(\w+)'?.*?^\1$", "", block, flags=re.S | re.M)  # drop heredocs
    # `<task-id>` and `<one line for the map>` are values, not redirects
    block = re.sub(r"<[^<>\n]+>", "PLACEHOLDER", block)
    # `$(date ...)` — a value at runtime, and its parens end the command here
    block = re.sub(r"\$\([^()]*\)", "SUBSTITUTED", block)
    block = block.replace("\\\n", " ")

    commands: list[list[str]] = []
    buffer = ""
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        buffer = f"{buffer}\n{line}" if buffer else line
        try:
            # Tokenize before splitting on `&&`/`|`/`;`, or a semicolon inside
            # a quoted --description ends the command
            lexer = shlex.shlex(buffer, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:  # unbalanced quotes: the command continues next line
            continue
        argv: list[str] = []
        for token in [*tokens, ";"]:
            if set(token) <= set("|&;()<>"):
                if argv[:1] == ["lrd"]:
                    commands.append(argv[1:])
                elif argv[:3] == ["python", "-m", "lrd"]:
                    commands.append(argv[3:])
                argv = []
            else:
                argv.append(token)
        buffer = ""
    return commands


@pytest.mark.parametrize("path", SKILL_FILES, ids=IDS)
def test_documented_commands_exist(path: Path) -> None:
    """Every `lrd ...` example parses against the real CLI."""
    parser = build_parser()
    for argv in _lrd_commands("\n".join(_fences(path.read_text(), "bash"))):
        try:
            parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"not a valid command: lrd {shlex.join(argv)}")


@pytest.mark.parametrize("path", SKILL_FILES, ids=IDS)
def test_skills_use_the_cli_not_the_python_api(path: Path) -> None:
    """LRD's own operations are documented as CLI calls.

    The CLI is tested, works from a task's working directory, and holds the
    invariants (commit grammar, writer lock, worktree isolation) that raw API
    calls bypass. Python in a skill is for systems LRD does not own.
    """
    text = path.read_text()
    offenders = [
        line.strip() for line in text.splitlines() if re.search(r"\b(from|import)\s+lrd\b", line)
    ]
    assert not offenders, f"uses the Python API instead of the CLI: {offenders}"


@pytest.mark.parametrize("path", SKILL_FILES, ids=IDS)
def test_python_snippets_are_valid(path: Path) -> None:
    """Snippets for external systems still have to be runnable code."""
    for snippet in _fences(path.read_text(), "python"):
        ast.parse(snippet)  # SyntaxError fails the test with the location


SKILL_DIRS = [p.parent for p in SKILL_FILES if p.name == "SKILL.md"]


@pytest.mark.parametrize("skill_dir", SKILL_DIRS, ids=lambda p: p.name)
def test_conforms_to_the_agent_skills_spec(skill_dir: Path) -> None:
    """Judged by the standard's own reference implementation.

    SKILL.md is a cross-vendor standard (agentskills.io) read by Claude Code,
    Codex, pi, Cursor and others; compliant loaders reject unknown top-level
    fields, so a skill that fails here cannot be shared or reused outside LRD.
    """
    skills_ref = pytest.importorskip("skills_ref", reason="pip install -e '.[dev]'")
    assert skills_ref.validate(skill_dir) == []


@pytest.mark.parametrize("skill_dir", SKILL_DIRS, ids=lambda p: p.name)
def test_lrd_extras_live_in_metadata(skill_dir: Path) -> None:
    """The spec's six fields only, with LRD's own keys namespaced inside."""
    import yaml

    frontmatter = yaml.safe_load((skill_dir / "SKILL.md").read_text().split("---")[1])
    assert set(frontmatter) <= {
        "name",
        "description",
        "license",
        "compatibility",
        "metadata",
        "allowed-tools",
    }
    extras = frontmatter.get("metadata") or {}
    # Spec metadata is a string→string map: a YAML list here breaks strict parsers
    assert all(isinstance(v, str) for v in extras.values()), extras
    assert all(k.startswith("lrd-") or k in ("version", "author") for k in extras), extras


@pytest.mark.parametrize(
    "path", [p for p in SKILL_FILES if p.name == "SKILL.md"], ids=lambda p: p.parent.name
)
def test_frontmatter_is_loadable(path: Path) -> None:
    """A skill the loader cannot read is a skill the agent never sees."""
    skill = Skill.from_file(path, level=2)
    assert skill.name == path.parent.name, "name must match its directory"
    assert skill.description.strip(), "description decides whether it is loaded"
    assert skill.triggers, "no triggers means it never activates"
    assert skill.content.strip(), "empty body"


def test_every_core_skill_ships() -> None:
    from lrd.capabilities.skills import CORE_SKILL_NAMES

    shipped = {p.parent.name for p in SKILL_FILES if p.name == "SKILL.md"}
    assert set(CORE_SKILL_NAMES) <= shipped


def test_referenced_files_exist() -> None:
    """A skill linking to a reference that was deleted sends the agent nowhere."""
    for path in SKILL_FILES:
        for link in re.findall(r"\]\(([^)]+\.md)\)", path.read_text()):
            if link.startswith("http"):
                continue
            assert (path.parent / link).exists(), f"{path.name} links to missing {link}"


def test_parser_is_shared_with_main() -> None:
    """The tests above are worthless if they check a copy of the CLI."""
    assert isinstance(build_parser(), argparse.ArgumentParser)


PROMPTS_PATH = Path(lrd.__file__).parent / "templates" / "prompts"
PROMPT_FILES = sorted(PROMPTS_PATH.glob("*.md"))
PROMPT_IDS = [p.name for p in PROMPT_FILES]


@pytest.mark.parametrize("path", PROMPT_FILES, ids=PROMPT_IDS)
def test_prompt_examples_are_valid_commands(path: Path) -> None:
    """The same check the skills get, for the prompts.

    Skills were held to the CLI and prompts were not, and the gap cost
    something measurable: `core_system.md` — the prompt every executor reads
    on every task — documented `lrd memory create` without `--description`,
    while the spec required one. 58% of a live instance's nodes came out with
    no authored description, which is the field recall matches on.
    """
    parser = build_parser()
    text = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "X", path.read_text(), flags=re.S)  # jinja
    for argv in _lrd_commands("\n".join(_fences(text, "bash"))):
        try:
            parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"not a valid command: lrd {shlex.join(argv)}")


@pytest.mark.parametrize("path", SKILL_FILES + PROMPT_FILES, ids=IDS + PROMPT_IDS)
def test_no_example_passes_the_same_flag_twice(path: Path) -> None:
    """argparse takes the last one silently, so a duplicate parses fine.

    Which is how three shipped examples ended up carrying two
    `--description` flags each — valid commands that quietly discard half of
    what they say, in files whose whole job is to be copied.
    """
    text = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "X", path.read_text(), flags=re.S)
    for argv in _lrd_commands("\n".join(_fences(text, "bash"))):
        flags = [a for a in argv if a.startswith("--")]
        duplicates = {f for f in flags if flags.count(f) > 1}
        assert not duplicates, f"lrd {shlex.join(argv)} repeats {sorted(duplicates)}"


@pytest.mark.parametrize("path", SKILL_FILES, ids=IDS)
def test_no_example_assumes_it_is_standing_in_the_instance(path: Path) -> None:
    """A skill runs inside a task's work dir, never the instance folder.

    The `memory` skill opened by saying so — "it works from any directory,
    the instance is found via LRD_DATA_PATH" — and then ended with
    `cd data/memory && git log`, which works only from the one directory an
    agent is never in. Paths into the instance go through the variable.
    """
    text = path.read_text()
    offenders = [
        line.strip()
        for block in _fences(text, "bash")
        for line in block.splitlines()
        if re.search(r"(?<![\w/$\"])(?:cd|ls|cat|grep -\w+)\s+[^|;&]*(?<![\w/])data/", line)
    ]
    # The same mistake wearing a different hat: `lrd bbs submit data "..."`
    # names the instance as a relative path, and resolves against the work
    # dir. It fails with "Target BBS not found at data/.bbs", which reads as
    # a broken instance rather than a wrong example.
    offenders += [
        f"lrd {shlex.join(argv)}"
        for argv in _lrd_commands("\n".join(_fences(text, "bash")))
        if any(a == "data" or a.startswith("data/") for a in argv)
    ]
    assert not offenders, f"assumes cwd is the instance: {offenders}"


@pytest.mark.parametrize("path", PROMPT_FILES, ids=PROMPT_IDS)
def test_prompts_use_the_cli_not_the_python_api(path: Path) -> None:
    """The rule the skills have always had, now applied where it leaked.

    `core_system.md` — the prompt every executor reads on every task — had a
    "Python API (Advanced)" section telling it to
    `from lrd.capabilities.memory import search_memory, create_entity`. The
    skills are tested for never doing that, and for the stated reason: the
    CLI is tested, works from a task's work dir, and holds the invariants
    (commit grammar, writer lock, worktree isolation) that raw calls bypass.
    Exempting the prompts meant the one document with the widest reach was
    teaching the opposite of every skill.
    """
    offenders = [
        line.strip()
        for line in path.read_text().splitlines()
        if re.search(r"\b(from|import)\s+lrd\b", line)
    ]
    assert not offenders, f"tells the executor to use the Python API: {offenders}"
