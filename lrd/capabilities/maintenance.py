"""Dreaming: memory maintenance on a git worktree, admitted by checks.

One job, `dream`, replaces consolidation and defrag (docs/DESIGN.md, "Memory").
It is an ordinary goal in the queue, executed by the ordinary executor;
what makes it safe is the protocol here:

- it runs in its own git worktree on a ``mem/dream`` branch, never touching
  main's working tree;
- before the daemon merges the branch it is **admitted mechanically** —
  memory's shape is sound, no pinned entry is gone, no entry a recent run
  used is gone. A dream that fails is left as a branch for review;
- an admitted dream is then **tried** before it merges, when the instance
  asks for it (`dream_trial_pairs`): its memory serves an extra arm of the
  next ordinary tasks, paired with main's, and it merges only if the pairs
  say it is not worse (`decide_trial`). Admission checks that memory is
  well-formed; only a trial can say whether it helps. Measured on two lab
  runs, admitted dreams taught habits that cost 14-30% more tool calls for
  no gain in correctness, and nothing between the dream and the merge could
  see it;
- the merge runs under the memory writer lock, retrying once from re-read
  main, and a merge that conflicts twice leaves the branch behind.

Job worktrees live under ``workspace/memory-jobs/`` (outside the memory repo,
in the ephemeral workspace) so main's status stays clean.
"""

import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lrd.capabilities import memory
from lrd.core import git, runlog
from lrd.core.result import Result

MAINTENANCE_SOURCE_PREFIX = "maintenance:"
JOBS = ("dream",)

#: An entry no run was given or read in this many runs may be forgotten.
FORGET_AFTER = 100
#: Transcripts a dream is pointed at, newest first.
DREAM_TRANSCRIPTS = 30
#: Where a dream under trial lives while its pairs accrue.
TRIAL_BRANCH = "mem/trial"
#: A trial that wins no correctness may cost at most this much more in tool calls.
TRIAL_COST_TOLERANCE_PCT = 5.0
#: A trial whose cost interval still straddles the tolerance keeps collecting
#: pairs, up to this many times its minimum, before the point estimate decides.
TRIAL_MAX_FACTOR = 3
#: Characters of memory, every file together. The index has its own ceiling
#: and retrieval its own budget, so this does not bound a prompt: it bounds
#: what a dream may keep. Without it memory only grew — over a 120-task lab
#: run four dreams added 38 entries and removed none, inert ones included
#: (advice to run a shell command in a world with no shell). A dream past it
#: must cut to add, and under a trial the cut is measured like the addition.
MEMORY_BUDGET = 8000


@dataclass
class MemoryJob:
    """A running maintenance job: its branch and isolated worktree."""

    name: str
    branch: str
    worktree: Path


@dataclass
class Admission:
    """What a dream changed, and whether it may merge."""

    added: int = 0
    removed: int = 0
    kept: int = 0
    refusals: list[str] = field(default_factory=list)
    trial: str = ""  # the trial's arm name when the dream went to trial, not main
    size: int = 0  # characters of memory after the dream

    @property
    def admitted(self) -> bool:
        return not self.refusals

    def summary(self) -> dict[str, Any]:
        return {"added": self.added, "removed": self.removed, "kept": self.kept, "size": self.size}


def _jobs_root(data_path: Path) -> Path:
    return data_path / "workspace" / "memory-jobs"


@dataclass
class Trial:
    """An admitted dream serving the trial arm of paired runs until decided."""

    name: str  # the arm's name in the run log: `memory:<dream task>`
    worktree: Path
    pairs: int  # pairs needed before deciding
    admission: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "worktree": str(self.worktree),
            "pairs": self.pairs,
            "admission": self.admission,
        }


def _trial_file(data_path: Path) -> Path:
    # In the state repo, not beside the job worktrees: losing it forgets a
    # trial while its branch lives on.
    return Path(data_path) / ".bbs" / "dreams" / "trial.json"


def load_trial(data_path: str | Path) -> Trial | None:
    """The dream under trial, if one is — and only while its worktree exists."""
    import json

    path = _trial_file(Path(data_path))
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
        trial = Trial(
            name=raw["name"],
            worktree=Path(raw["worktree"]),
            pairs=int(raw["pairs"]),
            admission=raw.get("admission") or {},
        )
    except (ValueError, KeyError, OSError):
        return None
    return trial if trial.worktree.is_dir() else None


def _open_trial(
    data_path: Path, job: MemoryJob, name: str, pairs: int, admission: "Admission"
) -> Result[Trial]:
    """Move an admitted dream to the trial branch and worktree."""
    import json

    base = memory.root(data_path)
    target = _jobs_root(data_path) / "trial"
    if git._run_git("branch", "-M", job.branch, TRIAL_BRANCH, cwd=base, check=False).returncode:
        return Result.fail(f"could not move {job.branch} to {TRIAL_BRANCH}")
    if git._run_git(
        "worktree", "move", str(job.worktree), str(target), cwd=base, check=False
    ).returncode:
        return Result.fail(f"could not move the dream's worktree to {target}")
    trial = Trial(name=name, worktree=target, pairs=pairs, admission=admission.summary())
    from lrd.core.staterepo import write_atomic

    write_atomic(_trial_file(data_path), json.dumps(trial.to_dict(), indent=2))
    return Result.ok(trial)


def decide_trial(
    effect: dict[str, Any] | None,
    pairs: int,
    tolerance_pct: float = TRIAL_COST_TOLERANCE_PCT,
    max_pairs: int | None = None,
) -> tuple[str, str] | None:
    """`("merge" | "discard", why)` once a trial can say; None until then.

    Fixed in advance and mechanical, in this order, from `pairs` on:

    1. a dream that loses more verified tasks than it wins is discarded —
       protective, so any net loss counts;
    2. one that wins more merges whatever it costs, **only if the win is real**
       (two-sided sign test p < 0.05). A raw count would not do: the first
       lab dream won 4 discordant pairs to 1 (p = 0.38) while costing 30%
       more tool calls, and a rule reading counts would have merged it;
    3. otherwise cost decides, on its **interval**, not its point estimate:
       merged when the 95% confidence sequence on tool calls lies under
       `tolerance_pct`, discarded when it lies above. While it straddles the
       tolerance the trial keeps collecting pairs — the sequence is
       anytime-valid, so reading it at every pair costs nothing — and only at
       `max_pairs` (default `TRIAL_MAX_FACTOR` × `pairs`) does the point
       estimate decide. At 20 pairs one task could flip the point estimate:
       on a lab run a dream stood at -1 verified after 17 pairs and even
       after 18, and +3.9% calls passed a 5% line the interval could not
       place on either side of.

    `effect` is `evolution.paired_effect` for the trial's arm.
    """
    if effect is None or effect["pairs"] < pairs:
        return None
    wins, losses = effect["verified_branch_only"], effect["verified_baseline_only"]
    calls = effect["tool_calls_pct"]
    p = effect.get("verified_p")
    tally = f"{effect['pairs']} pairs: verified +{wins}/-{losses}, tool calls {calls:+.1f}%"
    if losses > wins:
        return "discard", f"loses correctness ({tally})"
    if wins > losses and p is not None and p < 0.05:
        return "merge", f"gains correctness, p={p} ({tally})"
    interval = effect.get("cs95_pct")
    if interval:
        lo, hi = interval
        tally += f" [{lo:+.1f}, {hi:+.1f}]"
        if hi <= tolerance_pct:
            return "merge", f"not worse ({tally})"
        if lo > tolerance_pct:
            return "discard", f"costs more than {tolerance_pct:.0f}% for no proven gain ({tally})"
        if effect["pairs"] < (max_pairs or TRIAL_MAX_FACTOR * pairs):
            return None
        # At the cap, leaning better on correctness with cost not proven worse
        # is kept. Run 5 discarded a dream at 60 pairs that won verified +12/-4
        # (p 0.08) on a +10% point estimate whose interval reached below zero,
        # and the runs it would have fixed kept failing for the rest of the run.
        if wins > losses:
            return "merge", f"leans better, cost not proven worse ({tally})"
    if calls > tolerance_pct:
        return "discard", f"costs more than {tolerance_pct:.0f}% for no proven gain ({tally})"
    return "merge", f"not worse ({tally})"


def close_trial(data_path: str | Path, verdict: str, reason: str) -> Result[str]:
    """Merge or discard the dream under trial. Caller holds the memory writer lock.

    A discarded dream is archived, never deleted — `archive/mem-<stamp>` —
    like a retired evolution branch: it is what the evidence was made from.
    """
    from datetime import UTC, datetime

    data_path = Path(data_path)
    base = memory.root(data_path)
    trial = load_trial(data_path)
    if trial is None:
        return Result.fail("no memory trial is running")
    merged = False
    if verdict == "merge":
        memory.commit_pending(data_path)  # a merge over uncommitted files refuses
        msg = memory.format_memory_commit(
            "dream", f"trial passed: {reason}"[:50], trigger=trial.name, evidence=reason
        )
        for _ in range(2):
            if git.merge(TRIAL_BRANCH, message=msg, no_ff=True, cwd=base):
                merged = True
                break
            git.merge_abort(cwd=base)
    git.worktree_remove(trial.worktree, cwd=base, force=True)
    if merged:
        git.branch_delete(TRIAL_BRANCH, force=True, cwd=base)
        memory.refresh(data_path)
        runlog.append(data_path, "memory_merged", trial.name.removeprefix("memory:"))
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        git._run_git("branch", "-M", TRIAL_BRANCH, f"archive/mem-{stamp}", cwd=base, check=False)
    _trial_file(data_path).unlink(missing_ok=True)
    outcome = "merged" if merged else ("conflicted" if verdict == "merge" else "discarded")
    runlog.append(
        data_path,
        "memory_trial",
        trial.name.removeprefix("memory:"),
        verdict=outcome,
        reason=reason,
    )
    if verdict == "merge" and not merged:
        return Result.fail(f"trial passed but its merge conflicted twice; archived ({reason})")
    return Result.ok(outcome)


def start_memory_job(data_path: str | Path, name: str) -> Result[MemoryJob]:
    """Start a maintenance job: fresh worktree on a mem/<name> branch.

    Cleans up stale state from a previous failed run first — the new job
    always starts from current main. Call under the memory writer lock.
    """
    data_path = Path(data_path)
    base = memory.root(data_path)
    if not (base / ".git").exists():
        return Result.fail("memory is not a git repository")
    if name == "dream" and load_trial(data_path) is not None:
        # The next dream would start from main and could not see the one being
        # tried; dreaming waits for the verdict.
        return Result.fail("a dream is under trial; the next one waits for its verdict")

    # A branch needs a commit to grow from; baseline an empty repo.
    if not git.head(base):
        memory.ensure_repo(data_path)
        git.commit(
            memory.format_memory_commit("init", "memory repo baseline", trigger=f"schedule:{name}"),
            cwd=base,
            allow_empty=True,
        )

    memory.ignore_strays(base)
    branch = f"mem/{name}"
    worktree = _jobs_root(data_path) / name

    # Clean stale worktree/branch from a previous refused or killed run
    if worktree.exists():
        git.worktree_remove(worktree, cwd=base, force=True)
        shutil.rmtree(worktree, ignore_errors=True)
    git.branch_delete(branch, force=True, cwd=base)

    worktree.parent.mkdir(parents=True, exist_ok=True)
    if not git.worktree_add(worktree, branch, cwd=base, new_branch=True):
        return Result.fail(f"could not create worktree for job '{name}'")
    # The lessons are kept in a hive; the job edits the files rendered from it
    memory.refresh_in(worktree)

    return Result.ok(MemoryJob(name=name, branch=branch, worktree=worktree))


def usage(
    data_path: str | Path, runs: int = FORGET_AFTER
) -> tuple[Counter[str], Counter[str], int]:
    """How often entries and files were put in front of the last `runs` runs.

    Returns (entry uses keyed ``"<file>: <key>"``, file reads, runs counted),
    aggregated from `memory_used` run-log events. Usage is never written into
    memory itself — that would make every run a memory commit.
    """
    recent: list[str] = []
    for event in reversed(runlog.read(data_path, "task_start")):
        if event.get("task_id") and event["task_id"] not in recent:
            recent.append(event["task_id"])
        if len(recent) >= runs:
            break
    window = set(recent)
    injected: Counter[str] = Counter()
    read: Counter[str] = Counter()
    for event in runlog.read(data_path, "memory_used"):
        if event.get("task_id") not in window:
            continue
        injected.update(event.get("injected") or [])
        read.update(event.get("read") or [])
    return injected, read, len(recent)


def _used(entry: memory.Entry, injected: Counter[str], read: Counter[str]) -> bool:
    """An entry was used if it was injected, its file was read, or it is in the index."""
    return (
        entry.file == memory.INDEX
        or injected[f"{entry.file}: {entry.key}"] > 0
        or read[entry.file] > 0
    )


def size(root: str | Path) -> int:
    """Characters of memory under `root`, as runs see it: the index and the files.

    A memory kept in a hive is counted by its files, not the items holding them.
    """
    root = Path(root)
    from lrd.capabilities import memory_hive

    if memory_hive.is_hive(root):
        memory.refresh_in(root)
        return memory_hive.size(root)
    return sum(
        len(p.read_text(encoding="utf-8", errors="replace"))
        for p in root.rglob("*.md")
        if ".git" not in p.relative_to(root).parts
    )


def admit(
    data_path: str | Path,
    job: MemoryJob,
    forget_after: int = FORGET_AFTER,
    gate_values: list[str] | None = None,
    trial: bool = False,
    budget: int = MEMORY_BUDGET,
) -> Admission:
    """Check a dream's worktree against main before it may merge.

    Checks, not a judge: the shape is sound; no pinned entry is gone or
    reworded; no entry used in the last `forget_after` runs is gone.

    "Gone" is the one judgement, and both halves of it are mechanical. An
    entry is kept if its words survive anywhere — moved, or merged into a
    longer entry — or if one entry afterwards carries all of its sources:
    a rewrite or a merge keeps every source by the format's own rule, so the
    lesson's provenance is the identity a rewording cannot change. Without
    the second half every update to a used entry read as a deletion, and on
    a lab instance four dreams in five were refused for adding sources and
    updating a count, which froze memory after its first dream.

    Memory has a size `budget`; a dream that leaves it over **and** larger
    than it found it is refused — "if you add some, cut some". Cutting is
    only possible when an entry in use may go, and every entry in the index
    is in use by construction, so under a `trial` removing a used entry is
    not refused: the trial measures a cut as it measures an addition, and a
    cut that loses a task is discarded. Without a trial the refusal stands,
    because nothing else would notice a lesson that mattered was lost.
    """
    before = memory.entries(data_path)
    after = memory.entries_in(job.worktree)
    result = Admission(refusals=list(memory.problems_in(job.worktree)))
    result.size = size(job.worktree)
    found = size(memory.root(data_path))
    if result.size > budget and result.size > found:
        result.refusals.append(
            f"memory is {result.size:,} characters, over the {budget:,} budget (it was "
            f"{found:,}); cut to add — remove what runs cannot use or no longer need"
        )

    # A literal a verifier checks for, newly written into memory, is a gate's
    # answer turned into a lesson: every later run reads it and every later
    # gate passes for the wrong reason. `gate_values` comes from the daemon —
    # `runtime.verifier.gate_values`; capabilities must not import runtime.
    known = "\n".join(e.text for e in before)
    for value in sorted(set(gate_values or [])):
        if value in known:
            continue
        for entry in after:
            if value in entry.text:
                result.refusals.append(
                    f"wrote {value!r}, a value a verifier checks for, into "
                    f"{entry.file}: {entry.text[:80]}"
                )
                break

    surviving = [e.key for e in after]
    carried = [set(e.sources) for e in after]

    def words_survive(entry: memory.Entry) -> bool:
        return any(entry.key in text for text in surviving)

    def rewritten(entry: memory.Entry) -> bool:
        return bool(entry.sources) and any(set(entry.sources) <= held for held in carried)

    injected, read, _ = usage(data_path, forget_after)
    before_keys = {e.key for e in before}
    result.added = sum(1 for e in after if e.key not in before_keys)
    for entry in before:
        if words_survive(entry):
            result.kept += 1
            continue
        if entry.pinned:
            result.removed += 1
            result.refusals.append(
                f"removed or reworded a pinned entry: {entry.file}: {entry.text[:80]}"
            )
            continue
        if rewritten(entry):
            result.kept += 1
            continue
        result.removed += 1
        if _used(entry, injected, read) and not trial:
            result.refusals.append(
                f"removed an entry still in use: {entry.file}: {entry.text[:80]}"
            )
    return result


def _unsafe_dream(worktree: Path) -> str:
    """Why a dream's worktree is refused before the daemon reads it, or "".

    A link, a hard link or a special file anywhere; or a file git does not
    track that is not one of the rendered files (`procedures/`, `world/`,
    `people/`) or top-level scratch: an ignored file is one `git clean`
    leaves and admission never reads (a planted `.gitignore` hid one).
    """
    from lrd.capabilities import memory_hive

    if why := memory_hive.unsafe(worktree):
        return why
    listed = git._run_git(
        "status", "--porcelain", "--ignored", "--untracked-files=all", "-z", cwd=worktree, check=False
    )
    if listed.returncode != 0:
        return "its status cannot be read"
    for record in listed.stdout.split("\0"):
        code, path = record[:2], record[3:]
        if code not in ("??", "!!"):
            continue
        rendered = path.split("/", 1)[0] in memory_hive.VIEW  # only plain .md there is read
        scratch = "/" not in path and path.endswith(".md")
        if code == "??" or not (rendered or scratch):
            return f"{path} is a file memory does not keep"
    return ""


def merge_memory_job(
    data_path: str | Path,
    job: MemoryJob,
    trigger: str = "operator",
    forget_after: int = FORGET_AFTER,
    trial_pairs: int = 0,
    gate_values: list[str] | None = None,
    report: str = "",
) -> Result[Admission]:
    """Admit a finished dream, then try it or merge its branch back into main.

    Caller holds the memory writer lock. A dream that fails admission is not
    merged: the branch stays for review and the next dream starts afresh.
    With `trial_pairs`, an admitted dream is put under trial instead
    (`Admission.trial` is set) and merges only on `decide_trial`'s verdict.
    Otherwise the merge is --no-ff, retried once from re-read main.

    A dream edits and never commits: no `.git` is writable to a confined
    run. The daemon commits its worktree here, with `report` (the dream's
    final answer: its evidence rows and counts) as the message body.
    """
    data_path = Path(data_path)
    base = memory.root(data_path)
    # The dream wrote this worktree. Git here is pinned to the memory
    # repository's own record of it (`core.git.locate`), so a `.git` link it
    # rewrote makes every command refuse rather than follow it; and the
    # worktree must still be on the dream's branch, not moved onto another.
    if git.get_current_branch(cwd=job.worktree) != job.branch:
        git.worktree_remove(job.worktree, cwd=base, force=True)
        return Result.fail(f"dream refused: its worktree is no longer on {job.branch}")
    # Nothing the dream left is followed or kept out of sight: the daemon
    # reads and writes this tree unconfined (`memory_hive.unsafe`).
    if why := _unsafe_dream(job.worktree):
        git.worktree_remove(job.worktree, cwd=base, force=True)
        return Result.fail(f"dream refused: {why}")
    # What confined runs asked memory to record since the last snapshot,
    # recorded and committed first: a merge refuses to overwrite uncommitted
    # files, and the dream would be lost to it.
    memory.commit_pending(data_path)
    # Admission reads the worktree's files, so what it admits is what is on
    # disk. A dream that wrote its lessons and nothing committed them was
    # admitted ("+11 entries"), found 0 commits ahead, skipped its trial,
    # "merged" nothing, and had its worktree removed: the dream was lost and
    # the log said it merged. Commit what was admitted.
    message = memory.format_memory_commit("dream", _headline(report), trigger=trigger)
    if report.strip():
        # The head: the evidence rows come first in the answer.
        message += "\n\n" + report.strip()[:4000]
    # A dream changes memory through its files and the index only. The hive's
    # items are what admission does not read: a lesson written straight into
    # one would merge unadmitted, so whatever it did to them is undone.
    for kept in (".gitignore", "lessons", "index.md", "log.md"):  # one by one: a missing one fails all
        git._run_git("checkout", "HEAD", "--", kept, cwd=job.worktree, check=False)
        git._run_git("clean", "-fdq", "--", kept, cwd=job.worktree, check=False)
    memory.refresh_in(job.worktree, message, trigger=trigger)
    if git._run_git("status", "--porcelain", cwd=job.worktree, check=False).stdout.strip():
        git.commit(message, cwd=job.worktree)
    admission = admit(data_path, job, forget_after, gate_values, trial=bool(trial_pairs))
    runlog.append(
        data_path,
        "dream",
        trigger.removeprefix("task:") if trigger.startswith("task:") else "",
        admitted=admission.admitted,
        refusals=admission.refusals,
        **admission.summary(),
    )
    if not admission.admitted:
        git.worktree_remove(job.worktree, cwd=base, force=True)
        return Result.fail(
            f"dream refused, branch {job.branch} kept for review: " + "; ".join(admission.refusals)
        )
    ahead = git._run_git("rev-list", "--count", f"HEAD..{job.branch}", cwd=base, check=False)
    if trial_pairs and ahead.stdout.strip() not in ("", "0"):
        name = f"memory:{trigger.removeprefix('task:')}"
        opened = _open_trial(data_path, job, name, trial_pairs, admission)
        if not opened.success:
            git.worktree_remove(job.worktree, cwd=base, force=True)
            return Result.fail(opened.error or "could not open a trial")
        admission.trial = name
        return Result.ok(admission)

    msg = memory.format_memory_commit(
        "dream",
        f"+{admission.added} -{admission.removed} entries",
        trigger=trigger,
        evidence=f"worktree branch {job.branch}",
    )
    for _ in range(2):  # merge, then one retry from re-read main
        if git.merge(job.branch, message=msg, no_ff=True, cwd=base):
            git.worktree_remove(job.worktree, cwd=base, force=True)
            git.branch_delete(job.branch, force=True, cwd=base)
            memory.refresh(data_path)
            if ahead.stdout.strip() not in ("", "0"):
                runlog.append(data_path, "memory_merged", trigger.removeprefix("task:"))
            return Result.ok(admission)
        git.merge_abort(cwd=base)

    git.worktree_remove(job.worktree, cwd=base, force=True)
    return Result.fail(f"merge conflicted twice; branch {job.branch} left for next run")


def _headline(report: str) -> str:
    """The dream's own `dream: <summary>` line, if it wrote one."""
    for line in report.splitlines():
        line = line.strip().strip("`")
        if line.startswith("dream:"):
            return line.removeprefix("dream:").strip()[:50] or "memory edited"
    return "memory edited"


def last_dream(data_path: str | Path) -> str:
    """When the last admitted dream ran (ISO time), or '' if none has."""
    for event in reversed(runlog.read(data_path, "dream")):
        if event.get("admitted"):
            return str(event.get("ts", ""))
    return ""


def memory_changed(data_path: str | Path) -> str:
    """When a dream last changed main's memory (ISO time), or '' if none has."""
    events = runlog.read(data_path, "memory_merged")
    return str(events[-1].get("ts", "")) if events else ""


def made_with_current_memory(data_path: str | Path) -> set[str] | None:
    """Tasks that started after main's memory last changed; None if it never has.

    A dream revises the memory it finds, so its evidence is the runs made
    with that memory. Runs from before the last merge were made with another
    one — during a trial, the delivered run uses main's memory and the arm
    under trial is not kept, so the runs a dream read after its predecessor's
    trial were made *without* the memory being revised. On a lab run that
    taught "if the memory index is empty in your prompt, still book": a
    lesson about the trial's control arm, written into the memory it lacked.
    """
    changed = memory_changed(data_path)
    if not changed:
        return None
    return {
        str(e["task_id"])
        for e in runlog.read(data_path, "task_start")
        if e.get("task_id") and str(e.get("ts", "")) >= changed
    }


def outcomes(data_path: str | Path) -> dict[str, str]:
    """Each task's verdict, by task id: what its check said, when it had one.

    A dream was handed transcripts and nothing else, so it could not tell a
    run that passed its verifier from one that confidently booked the wrong
    slot — and the most useful lesson there is, the one a failed check
    teaches, never reached memory. The checker's own words come along on a
    failure: a checker built to keep its answer from the executor says which
    requirement failed and never the answer, and a gate that does give the
    answer away is caught at admission (`admit`'s `gate_values`).
    """
    said: dict[str, str] = {}
    for event in runlog.read(data_path, "gate_failed"):
        output = str(event.get("output") or "").strip()
        if event.get("task_id") and output:
            said[event["task_id"]] = output.splitlines()[-1][:200]
    verdicts: dict[str, str] = {}
    for event in runlog.read(data_path, "outcome"):
        task_id, ok = event.get("task_id"), event.get("verified")
        if not task_id or ok is None:
            continue
        verdicts[task_id] = (
            "passed its check" if ok else "FAILED its check: " + said.get(task_id, "(no output)")
        )
    return verdicts


def build_maintenance_goal(name: str, data_path: str | Path, rows: bool = False) -> str:
    """Render the goal text for a dream (executed by the executor)."""
    from lrd.templates import load_prompt

    data_path = Path(data_path)
    since = last_dream(data_path)
    transcripts = data_path / "workspace" / "transcripts"
    fresh = made_with_current_memory(data_path)
    found = transcripts.glob("*.jsonl") if transcripts.is_dir() else iter(())
    recent = sorted(
        (p for p in found if fresh is None or p.stem in fresh),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:DREAM_TRANSCRIPTS]
    injected, read, runs = usage(data_path)
    unused = [
        f"{e.file}: {e.text[:100]}"
        for e in memory.entries(data_path)
        if not e.pinned and not _used(e, injected, read)
    ]
    pinned = [f"{e.file}: {e.text[:100]}" for e in memory.entries(data_path) if e.pinned]
    verdicts = outcomes(data_path)
    return load_prompt(
        name,
        _data_path=data_path,
        transcripts=[(p.name, verdicts.get(p.stem, "")) for p in recent],
        transcripts_path=str(transcripts),
        since=since,
        changed=memory_changed(data_path),
        size=size(memory.root(data_path)),
        memory_budget=MEMORY_BUDGET,
        rows=rows,
        runs=runs,
        forget_after=FORGET_AFTER,
        unused=unused if runs >= FORGET_AFTER else [],
        pinned=pinned,
        index_budget=memory.INDEX_BUDGET,
    )


def parse_maintenance_source(source: str) -> str | None:
    """Job name from a task source ('maintenance:dream' → 'dream'), or None."""
    if source.startswith(MAINTENANCE_SOURCE_PREFIX):
        return source[len(MAINTENANCE_SOURCE_PREFIX) :]
    return None
