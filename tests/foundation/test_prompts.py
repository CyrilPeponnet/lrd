"""The prompts are the harness talking to the model — hold them to the code.

Jinja renders an unknown variable as the empty string. A prompt that asks for
`{{ verifier }}` and is handed nothing says "Verifier:" followed by silence,
and the model reads that as "there is no verifier" — a wrong prompt that
raises nothing and looks fine in a transcript. Nothing else checks this: the
prompts are prose, and prose does not fail a build.

So the call sites and the templates are compared mechanically, by reading both
rather than by keeping a list in step with them. Renaming a variable in either
one fails here.
"""

from __future__ import annotations

import ast
import pathlib

import pytest
from jinja2 import Environment, StrictUndefined, meta

import lrd
from lrd.templates import load_prompt

PROMPTS = pathlib.Path(lrd.__file__).parent / "templates" / "prompts"
SOURCE = pathlib.Path(lrd.__file__).parent
IDS = sorted(p.stem for p in PROMPTS.glob("*.md"))

#: Prompts whose name is computed at the call site, so the AST cannot read it.
#: They are rendered for real further down instead of being matched by name.
DYNAMIC = {"dream"}


def _call_sites() -> dict[str, set[str]]:
    """Template name → the variables its callers pass, read from the AST."""
    sites: dict[str, set[str]] = {}
    for path in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "load_prompt"):
                continue
            if not (node.args and isinstance(node.args[0], ast.Constant)):
                continue  # dynamic name — covered by the render test below
            name = node.args[0].value
            passed = {k.arg for k in node.keywords if k.arg and not k.arg.startswith("_")}
            sites.setdefault(name, set()).update(passed)
    return sites


def _needs(template: str) -> set[str]:
    """The variables a template actually reads, per Jinja's own parser."""
    source = (PROMPTS / f"{template}.md").read_text()
    return meta.find_undeclared_variables(Environment().parse(source))


@pytest.mark.parametrize("template", IDS, ids=IDS)
def test_every_variable_a_prompt_reads_is_passed_to_it(template: str) -> None:
    if template in DYNAMIC:
        pytest.skip("name computed at the call site; rendered for real below")
    sites = _call_sites()
    assert template in sites, f"{template}.md is loaded by nothing — dead prompt"
    missing = _needs(template) - sites[template]
    assert not missing, f"{template}.md reads {sorted(missing)}, which no caller passes"


@pytest.mark.parametrize("template", IDS, ids=IDS)
def test_no_prompt_is_shipped_without_a_reader(template: str) -> None:
    sites = _call_sites()
    assert template in sites or template in DYNAMIC, f"nothing loads {template}.md"


@pytest.mark.parametrize("template", IDS, ids=IDS)
def test_a_prompt_renders_with_nothing_silently_blank(template: str) -> None:
    """Rendered under StrictUndefined, so a missing variable raises here."""
    if template in DYNAMIC:
        pytest.skip("rendered through build_maintenance_goal below")
    sites = _call_sites()
    env = Environment(undefined=StrictUndefined)
    values = {name: f"<{name}>" for name in sites.get(template, set())}
    rendered = env.from_string((PROMPTS / f"{template}.md").read_text()).render(**values)
    assert rendered.strip()
    assert "{{" not in rendered and "{%" not in rendered


class TestMaintenancePromptsRenderForReal:
    """The one whose name is computed — rendered through its own builder."""

    @pytest.mark.parametrize("job", sorted(DYNAMIC))
    def test_it_renders_with_nothing_left_unsubstituted(
        self, job: str, lrd_workspace: pathlib.Path
    ) -> None:
        from lrd.capabilities.maintenance import build_maintenance_goal

        goal = build_maintenance_goal(job, lrd_workspace / "data")

        assert goal.strip()
        assert "{{" not in goal and "{%" not in goal
        assert "MEMORY.md" in goal and "source:" in goal  # the format it must keep


class TestTheContractIsInTheOnePromptEverybodyReads:
    """`core_system.md` is the executor contract — the markers must be in it."""

    @pytest.mark.parametrize(
        "marker",
        ["LRD-VERDICT:", "LRD-HEADLINE:", "LRD-PRODUCED:", "LRD-BLOCKED-BY:", "LRD-DELEGATED-TO:"],
    )
    def test_every_marker_lrd_reads_is_documented(self, marker: str) -> None:
        assert marker in load_prompt("core_system")

    def test_the_three_verdicts_are_all_named(self) -> None:
        text = load_prompt("core_system")
        for verdict in ("done", "delegated", "blocked"):
            assert f"LRD-VERDICT: {verdict}" in text


@pytest.mark.parametrize("template", IDS, ids=IDS)
def test_every_json_example_is_valid_json(template: str) -> None:
    """A prompt that demands valid JSON must show some.

    Four of these said "respond with a JSON object in this exact format" and
    then printed `"goal_met": true or false` or `"verdict": "merge" | "kill"`.
    A model that does exactly what it is told produces something
    `extract_json` returns None for, and the failure is silent and expensive:
    evaluation degrades to a default score with `goal_met: None`, which
    disables the escalation path that field exists to drive. The risk is
    worst on small models, which is where the judges run.
    """
    import json
    import re

    source = (PROMPTS / f"{template}.md").read_text()
    for block in re.findall(r"```json\n(.*?)```", source, re.S):
        try:
            json.loads(block)
        except json.JSONDecodeError as e:
            pytest.fail(f"{template}.md shows JSON that does not parse: {e}")
