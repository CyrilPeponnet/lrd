"""Instance creation - spawn new LRD agents as separate repositories.

Creates new LRD instances with:
- LLM-generated personas from role descriptions
- Ed25519 SSH keypair for crypto identity
- Framework code via git subtree
- Lineage tracking
"""

import contextlib
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from lrd.capabilities.lineage import Lineage, LineageFramework, LineageParent, save_lineage
from lrd.core import git
from lrd.identity.agent import AgentIdentity, create_agent
from lrd.identity.signing import fingerprint


@dataclass
class PersonaSpec:
    """Generated persona specification from role description."""

    persona: str  # Self-description text
    specialty: str  # Area of expertise
    traits: dict[str, float] = field(default_factory=dict)  # Big Five approximation
    values: list[str] = field(default_factory=list)
    style: str = ""  # Communication style
    # What this instance will let peers send it, in A2A `AgentSkill` shape.
    # Seeded from the role because a fresh instance has no track record and
    # still has to be findable; everything after this is earned or evolved.
    offers: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CreateResult:
    """Result of instance creation."""

    success: bool
    path: Path | None
    agent: AgentIdentity | None
    lineage: Lineage | None
    error: str = ""


def generate_persona_from_role(role: str) -> PersonaSpec:
    """Generate persona via executor from role description.

    Uses the executor (Claude Code) to generate a persona, keeping
    the architecture consistent - all LLM work flows through executors.

    Args:
        role: Role description (e.g., "kubernetes specialist").

    Returns:
        PersonaSpec with generated persona details.
    """
    import asyncio
    import json
    import re
    import tempfile
    from pathlib import Path

    from lrd.engine.executors import get_executor
    from lrd.templates import load_prompt

    prompt = load_prompt("persona_generation", role=role)

    async def _generate() -> PersonaSpec:
        executor = get_executor("claude_code", model="haiku")  # Use haiku for speed/cost

        with tempfile.TemporaryDirectory() as temp_dir:
            work_dir = Path(temp_dir)

            result = await executor.execute(
                goal=prompt,
                work_dir=work_dir,
                task_id="persona-gen",
                system_prompt="You are a persona generator. Respond only with valid JSON.",
                max_turns=1,
            )

        # Parse JSON from the model's final message.
        #
        # `summary` first, deliberately. `output` is the adapter's raw
        # protocol stream — for Claude Code, a JSON envelope whose keys are
        # `type`, `result`, `session_id`, `total_cost_usd`… The greedy regex
        # below matches that envelope, `json.loads` accepts it, and every
        # `data.get("persona", <default>)` then returns the default. So
        # `lrd create` reported success and produced the generic persona and
        # an empty `offers` list every time, with nothing to see.
        text = result.summary or result.output or ""

        # Extract JSON from response (may be wrapped in markdown)
        json_match = re.search(r"\{[\s\S]*\}", text)
        if json_match:
            try:
                data = json.loads(json_match.group())
                return PersonaSpec(
                    persona=data.get("persona", f"I am an LRD agent specializing in {role}."),
                    specialty=data.get("specialty", role),
                    traits=data.get("traits", {}),
                    values=data.get("values", ["verify_before_done"]),
                    style=data.get("style", "concise, technical"),
                    offers=[o for o in (data.get("offers") or []) if isinstance(o, dict)],
                )
            except json.JSONDecodeError:
                pass

        # Fallback if parsing fails
        return PersonaSpec(
            persona=f"I am an LRD agent specializing in {role}. I accomplish goals through careful planning and systematic execution.",
            specialty=role,
            traits={
                "methodical": 0.7,
                "curious": 0.6,
                "persistent": 0.7,
                "collaborative": 0.5,
                "decisive": 0.6,
            },
            values=["verify_before_done", "keep_it_simple"],
            style="concise, technical",
        )

    # Run async function
    try:
        return asyncio.run(_generate())
    except Exception:
        # Fallback on any error
        return PersonaSpec(
            persona=f"I am an LRD agent specializing in {role}. I accomplish goals through careful planning and systematic execution.",
            specialty=role,
            traits={
                "methodical": 0.7,
                "curious": 0.6,
                "persistent": 0.7,
                "collaborative": 0.5,
                "decisive": 0.6,
            },
            values=["verify_before_done", "keep_it_simple"],
            style="concise, technical",
        )


def _run_git_subtree(
    *args: str,
    cwd: str | Path,
) -> subprocess.CompletedProcess[str]:
    """Run a git subtree command.

    Args:
        *args: Subtree command arguments.
        cwd: Working directory.

    Returns:
        Completed process result.
    """
    return subprocess.run(
        ["git", "subtree", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _get_remote_head(repo_url: str) -> str:
    """Get HEAD commit hash from remote repository.

    Args:
        repo_url: Remote repository URL.

    Returns:
        Commit hash or empty string on failure.
    """
    result = subprocess.run(
        ["git", "ls-remote", repo_url, "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout:
        return result.stdout.split()[0][:12]
    return ""


def _get_current_repo_url(cwd: str | Path) -> str:
    """Get remote URL of current repository.

    Args:
        cwd: Repository path.

    Returns:
        Remote URL or empty string.
    """
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def create_instance(
    name: str,
    role: str,
    target_dir: str | Path | None = None,
    parent_repo: str | None = None,
    skip_persona_generation: bool = False,
) -> CreateResult:
    """Create a new LRD instance as a separate repository.

    Steps:
    1. Generate persona from role description (via LLM)
    2. Create git repository
    3. Add framework via git subtree
    4. Generate Ed25519 identity
    5. Initialize data structure
    6. Record lineage
    7. Create initial commit

    Args:
        name: Instance name (e.g., "atlas-k8s").
        role: Role description for persona generation.
        target_dir: Directory to create instance in (defaults to name).
        parent_repo: Parent repository URL (defaults to current repo).
        skip_persona_generation: Skip LLM and use default persona.

    Returns:
        CreateResult with instance details.
    """
    target_path = Path(target_dir or name).resolve()

    # Validate target doesn't exist
    if target_path.exists():
        return CreateResult(
            success=False,
            path=None,
            agent=None,
            lineage=None,
            error=f"Target directory already exists: {target_path}",
        )

    # Determine parent repository
    current_dir = Path.cwd()
    if parent_repo is None:
        parent_repo = _get_current_repo_url(current_dir)
        if not parent_repo:
            # Use current directory path as fallback
            parent_repo = str(current_dir)

    # Get parent info
    parent_fingerprint = ""
    parent_name = "lrd-core"
    agent_path = current_dir / "data" / "agent.md"
    if agent_path.exists():
        from lrd.identity.agent import load_agent

        try:
            parent_agent = load_agent(agent_path)
            parent_fingerprint = parent_agent.fingerprint
            parent_name = parent_agent.name
        except Exception:
            pass

    # Generate persona
    persona_spec: PersonaSpec | None = None
    if not skip_persona_generation:
        with contextlib.suppress(Exception):
            persona_spec = generate_persona_from_role(role)

    if persona_spec is None:
        persona_spec = PersonaSpec(
            persona=f"I am {name}, an LRD agent specializing in {role}.",
            specialty=role,
            traits={
                "methodical": 0.7,
                "curious": 0.6,
                "persistent": 0.7,
                "collaborative": 0.5,
                "decisive": 0.6,
            },
            values=["verify_before_done"],
            style="concise, technical",
        )

    try:
        # Create directory and initialize git
        target_path.mkdir(parents=True)
        git.init(target_path)
        from lrd.core import instance_repo

        instance_repo.exclude_host_files(target_path)

        # Configure git identity for the new repo
        subprocess.run(
            ["git", "config", "user.email", f"{name}@lrd.local"],
            cwd=target_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", name],
            cwd=target_path,
            check=True,
            capture_output=True,
        )

        # Create initial commit (required for subtree)
        readme_path = target_path / "README.md"
        readme_path.write_text(f"# {name}\n\nLRD agent: {role}\n")
        subprocess.run(
            ["git", "add", "README.md"],
            cwd=target_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", f"init: {name}"],
            cwd=target_path,
            check=True,
            capture_output=True,
        )

        # Add framework via git subtree
        framework_source = parent_repo
        subtree_result = _run_git_subtree(
            "add",
            "--prefix=lrd",
            framework_source,
            "main",
            "--squash",
            cwd=target_path,
        )

        if subtree_result.returncode != 0:
            # Try without squash for local repos
            subtree_result = _run_git_subtree(
                "add",
                "--prefix=lrd",
                framework_source,
                "main",
                cwd=target_path,
            )

        if subtree_result.returncode != 0:
            # Fallback: copy lrd directory if subtree fails
            import shutil

            src_lrd = current_dir / "lrd"
            if src_lrd.exists():
                shutil.copytree(src_lrd, target_path / "lrd")
                subprocess.run(
                    ["git", "add", "lrd"],
                    cwd=target_path,
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "commit", "-m", "add: framework code"],
                    cwd=target_path,
                    check=True,
                    capture_output=True,
                )

        # Both the subtree and the copy can fail — the subtree when the parent
        # is not reachable as a git repo, the copy when the process is not
        # standing in an LRD checkout. Until this said so, neither did: the
        # instance was reported "created successfully" and only revealed the
        # gap later, when `lrd update` or `lrd contribute` failed with
        # "fatal: 'lrd' does not exist; use 'git subtree add'" — which reads
        # as a broken instance rather than one that was never finished.
        if not (target_path / "lrd").exists():
            from lrd.core.console import warn

            warn(
                f"No framework subtree in {name}: 'git subtree add' failed against "
                f"{framework_source} and there is no ./lrd to copy. The instance runs "
                "on the installed lrd, but 'lrd update' and 'lrd contribute' will not "
                "work for it. Re-run from inside an LRD checkout, or pass --parent."
            )

        # Create data directory structure
        data_path = target_path / "data"
        _create_data_structure(data_path)

        # Generate identity and create agent
        agent = create_agent(
            name=name,
            data_path=data_path,
            persona=persona_spec.persona,
            capabilities=["shell", "python", "git", "files"],
            traits=persona_spec.traits,
            values=persona_spec.values,
            style=persona_spec.style,
            specialty=persona_spec.specialty,
            offers=persona_spec.offers,
        )

        # Get the agent's fingerprint for lineage
        key_path = data_path / "private" / "keys" / f"{name}_ed25519"
        agent_fingerprint = fingerprint(key_path) if key_path.exists() else ""

        # Create lineage record
        framework_commit = _get_remote_head(framework_source)
        if not framework_commit:
            # Get local HEAD
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=current_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            framework_commit = result.stdout.strip()[:12] if result.returncode == 0 else ""

        lineage = Lineage(
            id=agent_fingerprint,
            name=name,
            created=datetime.now(),
            generation=1,  # Child of root
            parent=LineageParent(
                name=parent_name,
                fingerprint=parent_fingerprint,
                repo=parent_repo,
            ),
            framework=LineageFramework(
                parent_source=parent_repo,
                root_source=parent_repo,  # Same as parent for gen 1
                subtree_prefix="lrd",
                parent_commit=framework_commit,
                root_commit=framework_commit,
                last_parent_sync=datetime.now(),
                last_root_sync=datetime.now(),
            ),
            children=[],
        )

        save_lineage(lineage, target_path / "lineage.yaml")

        # Phase 4: Capability Inheritance
        _inherit_capabilities(
            target_path=target_path,
            parent_path=current_dir,
        )

        # Create config.yaml
        _create_default_config(target_path / "config.yaml", name)

        # Inherit secrets from parent if available
        parent_secrets = get_parent_secrets()
        _maybe_inherit_secrets(target_path, parent_secrets)

        # Create pyproject.toml
        _create_pyproject(target_path / "pyproject.toml", name)

        # Initialize BBS (Bulletin Board System) for federation
        _init_bbs(data_path, agent, persona_spec)

        # Final commit with identity
        subprocess.run(
            ["git", "add", "-A"],
            cwd=target_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", f"genesis: {name} ({role})"],
            cwd=target_path,
            check=True,
            capture_output=True,
        )

        return CreateResult(
            success=True,
            path=target_path,
            agent=agent,
            lineage=lineage,
        )

    except Exception as e:
        # Cleanup on failure
        import shutil

        if target_path.exists():
            shutil.rmtree(target_path, ignore_errors=True)

        return CreateResult(
            success=False,
            path=None,
            agent=None,
            lineage=None,
            error=str(e),
        )


def _inherit_capabilities(
    target_path: Path,
    parent_path: Path,
) -> None:
    """Inherit core skills from parent.

    Args:
        target_path: New instance directory.
        parent_path: Parent LRD directory.
    """
    import shutil

    # Copy all skills from parent (core + domain), or install fresh if parent has none
    parent_skills = parent_path / "data" / "skills"
    child_skills_base = target_path / "data" / "skills"

    if parent_skills.exists() and any(parent_skills.iterdir()):
        # Copy entire skills directory (includes core and domain)
        shutil.copytree(parent_skills, child_skills_base, dirs_exist_ok=True)
    else:
        # Fallback: install the bootstrap skills from templates. `fleet` comes
        # too when the parent is federated, because a child of a federated
        # parent inherits its remote — and on an instance without one, the
        # fleet skill documents commands that answer "No fleet remote
        # configured". The common path above copies the parent's skills
        # wholesale, so this only runs for a parent that has none.
        try:
            from lrd.capabilities.skills import install_core_skills

            extras = ["fleet"] if _parent_is_federated(parent_path) else []
            install_core_skills(child_skills_base, extras=extras)
        except Exception:
            pass  # Skills module import failed, continue without


def _parent_is_federated(parent_path: Path) -> bool:
    """Does the parent have a fleet remote configured?

    Read straight from its config rather than asking the fleet layer, which
    would build a Fleet and touch the object store for a question that is one
    key lookup.
    """
    try:
        from lrd.core.config import load_config

        config = load_config(parent_path / "config.yaml") or {}
        connectors = (config.get("daemon") or {}).get("connectors") or {}
        return bool((connectors.get("fleet") or {}).get("remote"))
    except Exception:
        return False


def _create_data_structure(data_path: Path) -> None:
    """Create the data directory structure for a new instance.

    Args:
        data_path: Base data directory path.
    """
    dirs = [
        data_path / "memory",
        data_path / "skills" / "core",
        data_path / "skills" / "domain",
        data_path / "workspace",
        data_path / "workspace" / "spawn",
        data_path / "private" / "keys",
    ]

    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)

    # Memory and state are branches of the instance repo, checked out as
    # worktrees. Both are made here, first, while nothing has written into
    # them: a worktree is never laid over files already on disk.
    from lrd.capabilities.memory import ensure_repo
    from lrd.core import staterepo

    git.commit("init: memory", cwd=ensure_repo(data_path))
    staterepo.ensure(data_path)

    # Create .gitignore for private (only unencrypted keys)
    # Note: *.sops.yaml files CAN be committed - they're SOPS encrypted
    private_gitignore = data_path / "private" / ".gitignore"
    private_gitignore.write_text(
        "# Private keys - NEVER commit\n"
        "keys/\n"
        "*.pem\n"
        "*.key\n"
        "\n"
        "# Note: secrets.sops.yaml CAN be committed (it's encrypted)\n"
    )

    # Create .gitignore for data/ - memory is its own separate git repo
    data_gitignore = data_path / ".gitignore"
    # Patterns are anchored: an unanchored 'memory/' also matched
    # data/skills/core/memory/ and silently kept the core memory skill out
    # of every instance (found by the evolution loop dogfooding LRD)
    data_gitignore.write_text(
        "# Memory is a separate git repo for knowledge versioning\n"
        "/memory/\n"
        "# Workspace is ephemeral (task dirs, transcripts, job worktrees)\n"
        "/workspace/\n"
        "# The board, trust, people and run log are their own git repo\n"
        "/.bbs/\n"
    )


#: Where a child installs Hive from: the framework's own requirement.
HIVE = "hive @ git+https://github.com/CyrilPeponnet/hive.git@v0.11.0"


def _create_default_config(config_path: Path, name: str) -> None:
    """Create default configuration file.

    Args:
        config_path: Path to write config.
        name: Agent name.
    """
    import yaml

    config = {
        "agent": {
            "name": name,
        },
        "daemon": {
            "executor": "claude_code",
            # The adapter's own default is `plan`, in which Claude Code only
            # describes the work: a new instance did nothing. `acceptEdits`
            # cannot run commands or commit either. Confine it with
            # `daemon.sandbox` rather than by withholding its tools.
            "executor_config": {"permission_mode": "bypassPermissions"},
            "max_concurrent": 3,
            "enable_evaluation": True,
            "connectors": {},
        },
    }

    config_path.write_text(yaml.dump(config, default_flow_style=False))


def _create_pyproject(pyproject_path: Path, name: str) -> None:
    """Create pyproject.toml for the instance.

    Args:
        pyproject_path: Path to write pyproject.toml.
        name: Agent/project name.
    """
    # The framework arrives by git subtree, not from an index, so an instance
    # declares what the VENDORED code imports rather than depending on `lrd`
    # itself. Kept in step with the root pyproject by
    # tests/primitives/test_lineage.py, which compares the two lists —
    # previously this named `httpx`, which nothing has imported since v0.5
    # removed the provider layer, and omitted every dependency the framework
    # actually needs. And the floor said 3.11 while the framework it vendors
    # requires 3.12, so a child could install and then fail to import.
    content = f"""[project]
name = "{name}"
version = "0.1.0"
description = "LRD agent instance"
requires-python = ">=3.12"
dependencies = [
    "pyyaml>=6.0",
    "jinja2>=3.1",
    "rich>=13.0",
    "rich-argparse>=1.5",
    "argcomplete>=3.0",
    "{HIVE}",
]

[project.scripts]
{name} = "lrd.__main__:main"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.metadata]
allow-direct-references = true
"""

    pyproject_path.write_text(content)


def _init_bbs(
    data_path: Path,
    agent: "AgentIdentity",
    persona_spec: PersonaSpec,
) -> None:
    """Initialize BBS (Bulletin Board System) for the new agent.

    Creates the BBS directory structure and publishes the agent's BotCard.
    This enables federation with other agents via the BBS protocol.

    Args:
        data_path: Agent's data directory.
        agent: Agent identity.
        persona_spec: Persona specification with capabilities.
    """
    try:
        from lrd.capabilities.skills import load_skills
        from lrd.federation.bbs import BBS

        bbs = BBS(data_path, agent.name, agent.fingerprint)

        # Get installed skill names
        skills_path = data_path / "skills"
        skill_names = []
        if skills_path.exists():
            skills = load_skills(skills_path, level=1)
            skill_names = [s.name for s in skills]

        # Publish BotCard with skills
        bbs.publish_botcard(
            name=agent.name,
            description=persona_spec.persona[:200] if persona_spec.persona else agent.name,
            capabilities=agent.capabilities or ["shell", "python", "git", "files"],
            skills=skill_names,
        )

        # Add default trust entries for internal sources
        from lrd.federation.bbs import TrustLevel

        # Trust cron tasks (internal scheduled tasks)
        bbs.set_trust(
            agent_id="cron:*",
            fingerprint="internal:cron",
            level=TrustLevel.DELEGATED,
            granted_by="genesis",
            note="Internal scheduled tasks - auto-approve",
        )

        from lrd.core import staterepo

        staterepo.snapshot(data_path, "init: state")

    except Exception:
        # BBS initialization is optional - don't fail creation
        pass


def _maybe_inherit_secrets(
    child_path: Path,
    parent_secrets: dict[str, Any] | None,
) -> None:
    """Optionally copy non-sensitive inheritable config from parent.

    SECURITY: API keys and tokens are NEVER written to config.yaml.
    The child's config keeps ${ANTHROPIC_API_KEY} placeholder.
    Child must either:
    - Set ANTHROPIC_API_KEY environment variable, OR
    - Run 'lrd vault init' to create their own vault

    Inheritable (non-secret) config:
    - matrix.homeserver: Same server for federation
    - matrix.rooms: Child can join parent's rooms

    Non-inheritable:
    - API keys: NEVER written to config (security)
    - matrix.token: Child needs own Matrix identity

    Args:
        child_path: Path to child instance directory.
        parent_secrets: Parent's decrypted secrets dict, or None.
    """
    import yaml

    if not parent_secrets:
        return

    config_path = child_path / "config.yaml"
    if not config_path.exists():
        return

    config = yaml.safe_load(config_path.read_text()) or {}

    # Inherit Matrix homeserver and rooms (but NOT token or API keys)
    parent_matrix = parent_secrets.get("matrix", {})
    if parent_matrix.get("homeserver"):
        if "matrix" not in config:
            config["matrix"] = {}
        config["matrix"]["homeserver"] = parent_matrix["homeserver"]

    if parent_matrix.get("rooms"):
        if "matrix" not in config:
            config["matrix"] = {}
        config["matrix"]["rooms"] = parent_matrix["rooms"]

    config_path.write_text(yaml.dump(config, default_flow_style=False))


def get_parent_secrets() -> dict[str, Any] | None:
    """Get parent's decrypted secrets if available.

    Looks for vault file and mnemonic in environment.

    Returns:
        Decrypted secrets dict, or None if not available.
    """
    import os

    vault_path = Path.cwd() / "data" / "private" / "secrets.sops.yaml"
    if not vault_path.exists():
        return None

    mnemonic = os.environ.get("LRD_MNEMONIC")
    if not mnemonic:
        return None

    try:
        from lrd.core.vault import decrypt_vault, derive_age_identity

        age_identity = derive_age_identity(mnemonic)
        return decrypt_vault(vault_path, age_identity)
    except Exception:
        return None
