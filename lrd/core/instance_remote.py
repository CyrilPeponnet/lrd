"""Pushing the instance repo to its remote: what goes, and when.

An instance is one repository (`core/instance_repo.py`), so keeping a copy
elsewhere is one push of a fixed set of branches:

    main, memory, state     fast-forward only. A rejection means another host
                            pushed this instance, which is never resolved by
                            force.
    evolve/*, archive/*     forced and pruned: experiments come and go.
    transcripts             a snapshot of the working set with no history,
                            forced on every push (docs/DESIGN.md,
                            "Transcripts are a working set").

When is the `Debounce`: 30 seconds after the last change, and at most 5
minutes apart while changes keep coming, so a busy instance does not push on
every task and a steady one is never more than 5 minutes behind.

The remote must be private. Transcripts hold every file a run read and every
command it ran, and memory holds what the instance knows.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from lrd.core import git
from lrd.core.result import Result

#: Pushed fast-forward only.
BRANCHES = ("main", "memory", "state")
#: Pushed forced, and pruned on the remote when gone locally.
FORCED = ("evolve", "archive")
#: Where the transcript snapshot lives locally, outside `refs/heads` so it is
#: never a branch anyone checks out. Pushed as the `transcripts` branch.
TRANSCRIPTS_REF = "refs/lrd/transcripts"
TRANSCRIPT_BRANCH = "transcripts"

QUIET = 30.0
CEILING = 300.0

#: How a push that lost to another host's begins. Callers test for it: losing
#: means this host must stop working, not retry.
SUPERSEDED = "the remote has commits this host does not"


@dataclass
class Debounce:
    """Decides when a change is pushed: after `quiet`, or at the `ceiling`."""

    quiet: float = QUIET
    ceiling: float = CEILING
    seen: str = ""
    pushed_sig: str = ""
    pending_since: float | None = None
    last_change: float = 0.0

    def due(self, signature: str, now: float) -> bool:
        if signature != self.seen:
            self.seen = signature
            self.last_change = now
            if self.pending_since is None and signature != self.pushed_sig:
                self.pending_since = now
        if self.pending_since is None:
            return False
        return now - self.last_change >= self.quiet or now - self.pending_since >= self.ceiling

    def pushed(self, signature: str) -> None:
        self.pushed_sig = signature
        self.pending_since = None

    def failed(self, now: float) -> None:
        """Try again a quiet period from now, not on every tick."""
        self.last_change = now
        if self.pending_since is not None:
            self.pending_since = now


def signature(home: Path) -> str:
    """One string that changes whenever any pushed branch moves."""
    patterns = [f"refs/heads/{b}" for b in BRANCHES] + [f"refs/heads/{p}/" for p in FORCED]
    listed = git._run_git(
        "for-each-ref", "--format=%(refname) %(objectname)", *patterns, cwd=home, check=False
    ).stdout
    return hashlib.sha256(listed.encode()).hexdigest()


def snapshot_transcripts(home: Path, files: list[Path]) -> str:
    """Point `TRANSCRIPTS_REF` at an orphan commit of `files`; its id, or "".

    A new commit only when the set's content changed, so an idle instance does
    not re-push an identical snapshot.
    """
    if not files:
        return ""
    contents = {}
    for path in files:
        try:
            contents[path.name] = path.read_text(errors="replace")
        except OSError:
            continue
    tree = git.write_tree(contents, cwd=home)
    current = git.resolve_ref(TRANSCRIPTS_REF, home)
    if current and git.resolve_ref(f"{current}^{{tree}}", home) == tree:
        return current
    commit = git.commit_tree(tree, f"transcripts: {len(contents)} runs", cwd=home)
    git.update_ref(TRANSCRIPTS_REF, commit, home)
    return commit


def _lost_to_another_host(porcelain: str) -> bool:
    """A fast-forward refusal on `main`, `memory` or `state`, and nothing else.

    Only that means another host pushed this instance. A server hook, a
    protected branch or a file too large for the host is refused too
    (`[remote rejected]`), and treating it as a second host would stop all
    work for a problem a person must fix on the remote.
    """
    ours = {f"refs/heads/{b}" for b in BRANCHES}
    for line in porcelain.splitlines():
        flag, _, rest = line.partition("\t")
        if flag != "!" or "\t" not in rest:
            continue
        refs, _, summary = rest.partition("\t")
        if (
            refs.split(":")[-1] in ours
            and summary.startswith("[rejected]")
            and ("fetch first" in summary or "non-fast-forward" in summary)
        ):
            return True
    return False


def push(home: Path, url: str, transcripts: bool = True) -> Result[str]:
    """Push every instance branch to `url`. `ok(summary)` or `fail(git's words)`."""
    refspecs = [
        f"refs/heads/{b}:refs/heads/{b}"
        for b in BRANCHES
        if git.resolve_ref(f"refs/heads/{b}", home)
    ]
    refspecs += [f"+refs/heads/{p}/*:refs/heads/{p}/*" for p in FORCED]
    if transcripts and git.resolve_ref(TRANSCRIPTS_REF, home):
        refspecs.append(f"+{TRANSCRIPTS_REF}:refs/heads/{TRANSCRIPT_BRANCH}")
    result = git._run_git("push", "--porcelain", "--prune", url, *refspecs, cwd=home, check=False)
    if result.returncode != 0:
        reason = (result.stderr or result.stdout).strip()
        if _lost_to_another_host(result.stdout):
            reason = (
                f"{SUPERSEDED}: another host pushed this instance. Nothing was forced.\n{reason}"
            )
        return Result.fail(reason)
    updated = [
        line.split("\t")[1].split(":")[-1].removeprefix("refs/heads/")
        for line in result.stdout.splitlines()
        if line[:1] in ("*", "+", "-", " ") and "\t" in line
    ]
    return Result.ok(", ".join(updated) or "up to date")


def unpushed(home: Path, url: str) -> Result[list[str]]:
    """The branches of `BRANCHES` whose remote copy differs from this host's."""
    listed = git._run_git(
        "ls-remote", url, *(f"refs/heads/{b}" for b in BRANCHES), cwd=home, check=False
    )
    if listed.returncode != 0:
        return Result.fail(listed.stderr.strip() or "remote unreachable")
    remote = {}
    for line in listed.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        remote[ref.removeprefix("refs/heads/")] = sha
    return Result.ok(
        [
            b
            for b in BRANCHES
            if (local := git.resolve_ref(f"refs/heads/{b}", home)) and remote.get(b) != local
        ]
    )


def moved_on(home: Path, url: str) -> Result[list[str]]:
    """The branches of `BRANCHES` on which the remote has commits this host lacks.

    Non-empty means the instance ran somewhere else after this copy was last
    pushed: starting here would fork it. Fetched into `refs/lrd/remote/`, so
    nothing this host works on is touched. A branch the remote does not have
    yet (nothing pushed) is not a difference.
    """
    specs = [f"+refs/heads/{b}:refs/lrd/remote/{b}" for b in BRANCHES]
    fetched = git._run_git("fetch", "--quiet", "--no-tags", url, *specs, cwd=home, check=False)
    if fetched.returncode != 0:
        if "couldn't find remote ref" in fetched.stderr:
            # An empty remote, or one missing a branch: fetch each one alone.
            for spec in specs:
                git._run_git("fetch", "--quiet", "--no-tags", url, spec, cwd=home, check=False)
        else:
            return Result.fail(fetched.stderr.strip() or "remote unreachable")
    ahead = []
    for branch in BRANCHES:
        theirs = git.resolve_ref(f"refs/lrd/remote/{branch}", home)
        ours = git.resolve_ref(f"refs/heads/{branch}", home)
        if not theirs or theirs == ours:
            continue
        contained = git._run_git(
            "merge-base", "--is-ancestor", theirs, ours or theirs, cwd=home, check=False
        )
        if not ours or contained.returncode != 0:
            ahead.append(branch)
    return Result.ok(ahead)
