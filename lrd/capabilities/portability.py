"""Bringing an instance up on a new host from its remote: `lrd clone`.

The remote holds the instance repo (`core/instance_remote.py` pushes it). A
clone is that repository with its worktrees put back, its transcripts
unpacked, and its identity key restored from the vault with the 24 words.
What never travels is reported, not guessed at: paths that only meant
something on the old host, and the executor's own login.
See docs/DESIGN.md, "Portability".
"""

from __future__ import annotations

import io
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lrd.core import git, instance_remote, instance_repo, staterepo
from lrd.core.result import Result


@dataclass
class CloneReport:
    path: Path
    name: str = ""
    branches: list[str] = field(default_factory=list)
    queued: int = 0
    in_flight: int = 0
    transcripts: int = 0
    identity: str = ""  # "" when restored, else why not
    host_paths: list[str] = field(default_factory=list)


def clone_instance(url: str, target: Path, mnemonic: str | None) -> Result[CloneReport]:
    """Clone, and on any failure remove what this call created, so it can be retried."""
    if target.exists() and any(target.iterdir()):
        return Result.fail(f"{target} exists and is not empty")
    existed = target.exists()
    try:
        result = _clone(url, target, mnemonic)
    except Exception as error:  # a half-made instance is worse than none
        result = Result.fail(f"{type(error).__name__}: {error}")
    if not result.success:
        import shutil

        if existed:
            for entry in target.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        else:
            shutil.rmtree(target, ignore_errors=True)
    return result


def _clone(url: str, target: Path, mnemonic: str | None) -> Result[CloneReport]:
    cloned = git._run_git("clone", "--quiet", "--branch", "main", url, str(target), check=False)
    if cloned.returncode != 0:
        return Result.fail(f"git clone failed: {cloned.stderr.strip()}")
    report = CloneReport(path=target)
    data = target / "data"
    if git.trusted():
        # Made here, by this process (as `git.init` does for what it makes).
        git.trust(target / ".git")

    from lrd.identity.agent import load_agent

    try:
        agent = load_agent(data / "agent.md")
    except Exception as error:
        return Result.fail(f"cloned, but {data / 'agent.md'} is not an agent: {error}")
    report.name = agent.name
    git._run_git("config", "user.email", f"{agent.name}@lrd.local", cwd=target)
    git._run_git("config", "user.name", agent.name, cwd=target)
    instance_repo.exclude_host_files(target)

    remote = git._run_git(
        "for-each-ref", "refs/remotes/origin", "--format=%(refname:lstrip=3)", cwd=target
    ).stdout.split()
    for name in remote:
        if name in ("HEAD", "main", "transcripts"):
            continue
        git._run_git("branch", "--quiet", name, f"origin/{name}", cwd=target, check=False)
    report.branches = ["main", *sorted(n for n in remote if n not in ("HEAD", "main"))]

    from lrd.capabilities.memory import ensure_repo

    if "memory" not in remote or "state" not in remote:
        return Result.fail(
            "the remote has no memory or state branch: it was not pushed by `lrd push`"
        )
    ensure_repo(data)
    staterepo.ensure(data)

    tasks = data / ".bbs" / "tasks"
    report.queued = sum(1 for _ in (tasks / "approved").glob("*.json")) + sum(
        1 for _ in (tasks / "pending").glob("*.json")
    )
    report.in_flight = sum(1 for _ in (tasks / "running").glob("*.json"))

    if "transcripts" in remote:
        report.transcripts = _unpack_transcripts(target, data / "workspace" / "transcripts")

    report.identity = _restore_identity(data, agent.name, agent.fingerprint, mnemonic)
    report.host_paths = _foreign_paths(target / "config.yaml")
    return Result.ok(report)


def _unpack_transcripts(home: Path, into: Path) -> int:
    import subprocess

    args = ("archive", "--format=tar", f"origin/{instance_remote.TRANSCRIPT_BRANCH}")
    env = git._environment(args, home, None)
    if isinstance(env, str):
        return 0
    archived = subprocess.run(
        ["git", *git.SAFE, *args], cwd=home, env=env, capture_output=True, check=False
    )
    if archived.returncode != 0:
        return 0
    archive = archived.stdout
    into.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            name = Path(member.name).name
            if not member.isfile() or not name.endswith(".jsonl"):
                continue
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            (into / name).write_bytes(extracted.read())
            count += 1
    return count


def _restore_identity(data: Path, name: str, fingerprint: str, mnemonic: str | None) -> str:
    from lrd.identity.keyring import in_vault, restore

    if not in_vault(data):
        return (
            "the vault holds no identity key (on the old host: `lrd vault keep-identity`), "
            f"so copy private/keys/{name}_ed25519 across by hand"
        )
    if not mnemonic:
        return "no mnemonic given; run `lrd vault restore-identity` with it"
    result = restore(data, name, fingerprint, mnemonic)
    return "" if result.success else str(result.error)


def _foreign_paths(config: Path) -> list[str]:
    """Absolute paths in `config.yaml` that do not exist here, as `a.b.c: /path`."""
    import yaml

    try:
        loaded = yaml.safe_load(config.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    found: list[str] = []

    def walk(node: Any, trail: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{trail}.{key}" if trail else str(key))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{trail}[{i}]")
        elif (
            isinstance(node, str)
            and node.startswith(("/", "~/"))
            and not Path(node).expanduser().exists()
        ):
            found.append(f"{trail}: {node}")

    walk(loaded, "")
    return found
