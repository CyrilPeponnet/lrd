"""Templates for LRD instance creation and prompts.

Prompts are part of the harness, so an instance may override any of them by
dropping a file of the same name in ``data/prompts/``. Evolution has always
been allowed to write there; until this resolution existed, nothing read it,
and an experiment that edited a prompt was a guaranteed null result.
"""

import os
from importlib.resources import files
from pathlib import Path
from typing import Any

PROMPTS_DIR = "prompts"


def _instance_prompts(data_path: str | Path | None) -> Path | None:
    """Where this run's prompt overrides live, if anywhere.

    An explicit path wins — a task routed through an evolution experiment must
    read that experiment's prompts. Otherwise fall back to the instance the
    process belongs to, which every LRD subprocess inherits.
    """
    root = data_path or os.environ.get("LRD_DATA_PATH")
    return Path(root) / PROMPTS_DIR if root else None


def load_prompt(_template: str, _data_path: str | Path | None = None, **kwargs: Any) -> str:
    """Load and optionally render a prompt template.

    Resolution: ``<data>/prompts/{_template}.md`` if present, else the one
    packaged in ``lrd/templates/prompts/``.

    Parameters are underscore-prefixed so template variables can use any
    natural name ('name', 'goal', ...) without colliding with them.

    Args:
        _template: Template name (without .md extension).
        _data_path: Instance (or experiment) data directory to check first.
        **kwargs: Variables to substitute in the template.

    Returns:
        The rendered prompt string.

    Example:
        # Load without variables
        core = load_prompt("core_system")

        # Load with Jinja2 rendering
        eval_prompt = load_prompt("evaluation", goal="...", outcome="...")
    """
    override = _instance_prompts(_data_path)
    if override is not None and (override / f"{_template}.md").exists():
        content = (override / f"{_template}.md").read_text()
    else:
        content = files("lrd.templates.prompts").joinpath(f"{_template}.md").read_text()

    if kwargs:
        # Sandboxed: an override comes from the instance or an experiment's
        # branch, which a run wrote, and the daemon renders it in its own
        # process. A plain Template reaches Python through any attribute
        # (`{{ x.__class__.__mro__ }}`); the sandbox refuses those.
        from jinja2.sandbox import SandboxedEnvironment

        template = SandboxedEnvironment().from_string(content)
        # jinja2 ships no type information, so `render` is Any. It returns a
        # string; str() records that rather than leaking Any to every caller.
        return str(template.render(**kwargs))

    return content
