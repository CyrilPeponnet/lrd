"""Skill management - reusable capabilities.

Skills follow the Agent Skills open standard (https://agentskills.io): a
directory whose SKILL.md carries YAML frontmatter and instructions, read by
Claude Code, Codex, pi, Cursor and 20+ other harnesses. The spec allows only
six frontmatter fields — name, description, license, compatibility, metadata,
allowed-tools — and compliant loaders reject anything else, so LRD's own
extras live in `metadata` under an `lrd-` prefix as comma-separated strings
(spec `metadata` values must be strings).

Stored in data/skills/{core,domain}/; loaded from disk, never hardcoded.
"""

import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lrd.core.frontmatter import load_node, save_node

# Core skill names - essential skills that ship with LRD
#: What every instance gets, because the self-improvement loop does not close
#: without them: what it knows (`memory`), how it extends itself (`skills`),
#: how it improves itself (`self-improvement`), and how it hands work to its
#: own future (`scheduling` — mostly `lrd bbs submit`, not cron).
#:
#: Deliberately short. A skill costs its description in EVERY run whether or
#: not it is used, and the real cost is not the tokens: a model choosing among
#: eight skills, two of them for infrastructure this instance cannot reach, is
#: likelier to reach for the wrong one. Eight defaults cost ~556 characters of
#: always-on description; these four cost ~1,141 — and every one of them is
#: about the instance itself, so none is ever irrelevant.
# Installed on every instance, so paid in every run's context. `self-repair`
# earns the fifth slot because it is the only route by which an instance turns
# a failure it keeps hitting into a fix instead of a workaround — the loop
# that finds framework defects, which is what this has actually proved good
# at. Without it in the always-available set the instance writes a third
# memory about the workaround and never reports the cause.
CORE_SKILL_NAMES = ["memory", "skills", "self-improvement", "scheduling", "self-repair"]

#: Installed only when the thing they describe exists. `fleet` documents
#: `lrd fleet peers` / `fleet send`, which answer "No fleet remote configured"
#: on an instance that has none — and its own `compatibility` says so.
CONDITIONAL_SKILL_NAMES = {"fleet": "fleet"}

#: Shipped, not installed. `children` documents `lrd create`, which an
#: operator runs once and an agent almost never runs at all.
OPTIONAL_SKILL_NAMES = ["children"]

#: Examples of a domain skill, not defaults. Both declare reach no template
#: can honestly claim — `incident-management` needs kubectl and a cluster,
#: `observability` a Prometheus — so on an instance without them they are
#: instructions for work that cannot be done.
DOMAIN_SKILL_NAMES: list[str] = []

# Frontmatter keys the spec defines, plus the pre-migration LRD extras that
# `_skill_list` reads for back-compat. Everything else is passed through.
_SPEC_FIELDS = ("name", "description", "license", "compatibility", "metadata", "allowed-tools")
_RESERVED = {*_SPEC_FIELDS, "triggers", "dependencies", "requirements"}


def _skill_list(metadata: dict[str, Any], spec_key: str, *legacy: str) -> list[str]:
    """Read a list-valued extra from `metadata`, or from a legacy top-level key.

    Spec metadata values are strings, so lists are comma-separated there.
    Instances created before the migration still carry YAML lists at the top
    level, and they must keep working.

    Args:
        metadata: Parsed frontmatter.
        spec_key: Key inside the spec's `metadata` map, e.g. 'lrd-triggers'.
        *legacy: Top-level keys to fall back to, in order.

    Returns:
        The values, in order, with blanks dropped.
    """
    raw: Any = (metadata.get("metadata") or {}).get(spec_key)
    if raw is None:
        raw = next((metadata[key] for key in legacy if key in metadata), None)
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return [str(item).strip() for item in (raw or []) if str(item).strip()]


@dataclass
class Skill:
    """A skill definition."""

    name: str
    description: str
    triggers: list[str]
    content: str
    path: Path | None = None
    level: int = 1  # 1=metadata only, 2=full content
    requirements: list[str] = field(default_factory=list)  # prerequisite skills
    needs: list[str] = field(default_factory=list)  # capability tokens, see core.capability
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: Path, level: int = 1) -> "Skill":
        """Load skill from SKILL.md file.

        Args:
            path: Path to SKILL.md.
            level: 1 for metadata only, 2 for full content.

        Returns:
            Skill instance.
        """
        metadata, content = load_node(path)

        # Handle description that may be multiline string
        description = metadata.get("description", "")
        if isinstance(description, str):
            description = description.strip()[:200]

        skill = cls(
            name=metadata.get("name", path.parent.name),
            description=description,
            triggers=_skill_list(metadata, "lrd-triggers", "triggers"),
            content=content if level >= 2 else "",
            path=path,
            level=level,
            requirements=_skill_list(metadata, "lrd-requires", "dependencies", "requirements"),
            needs=_skill_list(metadata, "lrd-needs"),
            metadata={
                # Unknown top-level keys (pre-migration skills) first, then the
                # spec's own fields, which win on conflict.
                **{k: v for k, v in metadata.items() if k not in _RESERVED},
                **(metadata.get("metadata") or {}),
                **{
                    key: metadata[key]
                    for key in ("license", "compatibility", "allowed-tools")
                    if metadata.get(key)
                },
            },
        )
        # Category is the directory the skill lives in — like a memory node's
        # type. Deriving it beats a frontmatter copy that can disagree.
        skill.metadata.setdefault("category", path.parent.parent.name)

        return skill

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "name": self.name,
            "description": self.description,
            "triggers": self.triggers,
            "requirements": self.requirements,
            "needs": self.needs,
            **self.metadata,
        }

    def load_content(self) -> str:
        """Load full content if not already loaded."""
        if self.content or not self.path:
            return self.content

        _, content = load_node(self.path)
        self.content = content
        self.level = 2
        return content


def load_skills(
    skills_path: str | Path,
    level: int = 1,
) -> list[Skill]:
    """Load all skills from a directory.

    Args:
        skills_path: Path to skills directory.
        level: Content level (1=metadata, 2=full).

    Returns:
        List of Skill instances.
    """
    skills_path = Path(skills_path)

    if not skills_path.exists():
        return []

    skills = []
    for skill_file in skills_path.rglob("SKILL.md"):
        try:
            skill = Skill.from_file(skill_file, level)
            skills.append(skill)
        except Exception:
            continue

    return sorted(skills, key=lambda s: s.name)


def create_skill(
    skills_path: str | Path,
    name: str,
    description: str,
    triggers: list[str],
    content: str,
    category: str = "domain",
    requirements: list[str] | None = None,
    license: str = "",
    compatibility: str = "",
) -> Skill:
    """Create a new skill with spec-compliant frontmatter.

    Args:
        skills_path: Base skills directory.
        name: Skill name (slugified — the spec requires it to match the
            directory, lowercase, hyphen-separated).
        description: What it does and when to use it.
        triggers: Keywords that activate this skill.
        content: Full skill instructions.
        category: Skill category (core, domain, etc.) — the directory it
            lives in, not a frontmatter field.
        requirements: Prerequisite skills.
        license: License name or bundled file reference.
        compatibility: Environment requirements, e.g. required commands or
            network access (spec field, max 500 chars).

    Returns:
        Created Skill.
    """
    skills_path = Path(skills_path)

    # The spec requires name == directory name, lowercase, no spaces
    slug = "-".join(name.lower().split())
    skill_dir = skills_path / category / slug
    skill_dir.mkdir(parents=True, exist_ok=True)

    skill_file = skill_dir / "SKILL.md"
    metadata: dict[str, Any] = {"name": slug, "description": description}
    if license:
        metadata["license"] = license
    if compatibility:
        metadata["compatibility"] = compatibility
    # LRD's extras go in `metadata` as strings — six top-level fields only
    extras = {}
    if triggers:
        extras["lrd-triggers"] = ", ".join(triggers)
    if requirements:
        extras["lrd-requires"] = ", ".join(requirements)
    if extras:
        metadata["metadata"] = extras

    save_node(skill_file, metadata, content)

    return Skill.from_file(skill_file, level=2)


def _get_bundled_skills_path() -> Path | None:
    """Get path to bundled core skills in the package.

    Looks in lrd/templates/skills/ which is bundled with the package.

    Returns:
        Path to templates/skills or None if not found.
    """
    # Use importlib.resources for robust package resource access
    try:
        from importlib.resources import files

        templates_path = files("lrd.templates").joinpath("skills")
        # Convert to Path for filesystem operations
        # This works for both installed packages and development mode
        if hasattr(templates_path, "_path"):
            # Traversable from importlib.resources
            path = Path(str(templates_path))
        else:
            path = Path(templates_path)  # type: ignore[arg-type]

        if path.exists() and any(path.iterdir()):
            return path
    except (ImportError, TypeError, FileNotFoundError):
        pass

    # Fallback: try relative to this file
    this_file = Path(__file__)
    fallback = this_file.parent.parent / "templates" / "skills"
    if fallback.exists() and any(fallback.iterdir()):
        return fallback

    return None


def bundled_skills() -> dict[str, str]:
    """Every skill shipped with the package: name -> "core" or "domain".

    What `lrd skills install` can offer, and what an instance did NOT get by
    default. Reads the bundle rather than a hand-kept list, so a skill added
    to `templates/skills/` is installable the moment it exists.
    """
    root = _get_bundled_skills_path()
    if root is None:
        return {}
    found: dict[str, str] = {}
    for path in sorted(root.glob("*/SKILL.md")):
        found[path.parent.name] = "core"
    for path in sorted(root.glob("domain/*/SKILL.md")):
        found[path.parent.name] = "domain"
    return found


def install_core_skills(
    skills_path: str | Path,
    *,
    extras: Sequence[str] = (),
) -> list[Skill]:
    """Install the bootstrap skills by copying from bundled package data.

    Args:
        skills_path: Path to skills directory (e.g., data/skills/).
        extras: Further bundled skills to install beside the core set —
            `fleet` when this instance has a remote, or anything an operator
            asks for by name. Unknown names are ignored rather than raising:
            a typo in a config should not stop an instance being created.

    Returns:
        List of installed skills.
    """
    skills_path = Path(skills_path)

    # Find bundled skills
    bundled_path = _get_bundled_skills_path()

    if bundled_path is None:
        # No bundled skills found - return empty
        return []

    installed = []

    # Install core skills
    target_core = skills_path / "core"
    target_core.mkdir(parents=True, exist_ok=True)

    for skill_name in [*CORE_SKILL_NAMES, *extras]:
        src_skill = bundled_path / skill_name
        dst_skill = target_core / skill_name

        if src_skill.exists() and not dst_skill.exists():
            shutil.copytree(src_skill, dst_skill)

        # Load the installed skill
        skill_file = dst_skill / "SKILL.md"
        if skill_file.exists():
            try:
                skill = Skill.from_file(skill_file, level=2)
                installed.append(skill)
            except Exception:
                continue

    # Install domain skills
    target_domain = skills_path / "domain"
    target_domain.mkdir(parents=True, exist_ok=True)

    for skill_name in DOMAIN_SKILL_NAMES:
        src_skill = bundled_path / "domain" / skill_name
        dst_skill = target_domain / skill_name

        if src_skill.exists() and not dst_skill.exists():
            shutil.copytree(src_skill, dst_skill)

        # Load the installed skill
        skill_file = dst_skill / "SKILL.md"
        if skill_file.exists():
            try:
                skill = Skill.from_file(skill_file, level=2)
                installed.append(skill)
            except Exception:
                continue

    return installed


def usable_skills(
    skills: list[Skill],
    declared: Iterable[str] = (),
) -> tuple[list[Skill], list[tuple[Skill, list[str]]]]:
    """Split skills into what this instance can run and what it cannot.

    A skill whose capabilities are missing is worse than absent: the agent
    follows instructions it cannot carry out, and the bad score lands on the
    harness instead of on the missing tool.

    Args:
        skills: Loaded skills.
        declared: Operator-asserted capability tokens (`daemon.capabilities`).

    Returns:
        (usable, withheld) where withheld pairs each skill with what it lacks.
    """
    from lrd.core.capability import unmet

    usable: list[Skill] = []
    withheld: list[tuple[Skill, list[str]]] = []
    for skill in skills:
        missing = unmet(skill.needs, declared)
        (withheld.append((skill, missing)) if missing else usable.append(skill))
    return usable, withheld


def stage_skills(skills: list[Skill], stage_root: Path, layout: str) -> list[str]:
    """Put skills where a harness discovers them natively.

    Harnesses read `SKILL.md` themselves and handle progressive disclosure, so
    LRD's job is only to decide *which* skills a run may see and place them
    where that harness looks — `.claude/skills/` for Claude Code, a `--skill`
    path for pi. The stage lives outside the managed repo, so a task never
    finds untracked files in the tree it is committing.

    Copies rather than symlinks: a directory walk that does not follow links
    would find nothing (`Path.rglob` is one), and an invisible skill is the
    failure this staging exists to prevent. Copying also keeps a task from
    editing the real skill through the link — harness changes belong to the
    evolution gate, not to a task in flight.

    Args:
        skills: Skills to expose (already filtered by capability).
        stage_root: Directory to build the tree under; recreated each run.
        layout: Relative path inside it, from the adapter.

    Returns:
        Names of the skills staged.
    """
    target = stage_root / layout
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)

    staged = []
    for skill in skills:
        if skill.path is None:
            continue
        source = skill.path.parent
        shutil.copytree(source, target / source.name, symlinks=False, dirs_exist_ok=True)
        staged.append(skill.name)
    return staged
