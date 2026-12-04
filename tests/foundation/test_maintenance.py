"""Dreaming: a worktree job, admitted by checks before it merges."""

import subprocess
from pathlib import Path

import pytest

from lrd.capabilities.maintenance import (
    admit,
    build_maintenance_goal,
    merge_memory_job,
    parse_maintenance_source,
    start_memory_job,
    usage,
)
from lrd.capabilities.memory import INDEX, add_entry, entries, read_index
from lrd.core import git, runlog


@pytest.fixture
def data(lrd_workspace: Path) -> Path:
    data = lrd_workspace / "data"
    add_entry(data, "Deploys need the VPN up first", file="procedures/deploy", source="task:a")
    add_entry(data, "Never deploy on Friday", file="procedures/deploy", source="operator", pin=True)
    add_entry(data, "Staging database lives on db-2", file="world/staging", source="task:b")
    return data


def _rewrite(worktree: Path, name: str, keep: list[str]) -> None:
    """Rewrite a file in the dream's worktree keeping only the lines containing `keep`."""
    path = worktree / name
    lines = [line for line in path.read_text().splitlines() if not line.startswith("- ")]
    lines += [line for line in path.read_text().splitlines() if any(k in line for k in keep)]
    path.write_text("\n".join(lines) + "\n")
    git.commit("dream: test", cwd=worktree)


def _runs(
    data: Path, n: int, injected: list[str] | None = None, read: list[str] | None = None
) -> None:
    for i in range(n):
        runlog.append(data, "task_start", f"t{i}")
    if injected or read:
        runlog.append(data, "memory_used", "t0", injected=injected or [], read=read or [])


class TestLifecycle:
    def test_start_creates_worktree_on_branch(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None and job.worktree.exists()
        assert git.get_current_branch(cwd=job.worktree) == "mem/dream"
        assert git.get_current_branch(cwd=data / "memory") != "mem/dream"

    def test_admitted_dream_merges(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text()
            + "- Roll back with the previous image tag [source: task:c; added: 2026-10-06]\n"
        )
        git.commit("dream: add", cwd=job.worktree)

        merged = merge_memory_job(data, job, trigger="task:dream1")
        assert merged.success and merged.value is not None
        summary = merged.value.summary()
        assert {k: summary[k] for k in ("added", "removed", "kept")} == {
            "added": 1,
            "removed": 0,
            "kept": 3,
        }
        assert any("previous image tag" in e.text for e in entries(data))
        assert not job.worktree.exists()
        (event,) = runlog.read(data, "dream")
        assert event["admitted"] and event["task_id"] == "dream1"

    def test_empty_dream_merges(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        assert merge_memory_job(data, job).success

    def test_parse_source(self) -> None:
        assert parse_maintenance_source("maintenance:dream") == "dream"
        assert parse_maintenance_source("followup:1") is None


class TestAdmission:
    def test_removing_a_pinned_entry_is_refused(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        _rewrite(job.worktree, "procedures/deploy.md", keep=["VPN"])
        merged = merge_memory_job(data, job)
        assert not merged.success and "pinned" in (merged.error or "")
        # Refused dreams are kept for review, and main is untouched
        branches = subprocess.run(
            ["git", "branch"], cwd=data / "memory", capture_output=True, text=True
        ).stdout
        assert "mem/dream" in branches
        assert any(e.pinned for e in entries(data))

    def test_removing_a_used_entry_is_refused(self, data: Path) -> None:
        _runs(data, 5, read=["world/staging.md"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        _rewrite(job.worktree, "world/staging.md", keep=[])
        admission = admit(data, job)
        assert not admission.admitted and "still in use" in admission.refusals[0]

    def test_removing_an_unused_entry_is_allowed(self, data: Path) -> None:
        _runs(data, 5, injected=["procedures/deploy.md: deploys need the vpn up first"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        _rewrite(job.worktree, "world/staging.md", keep=[])
        admission = admit(data, job)
        assert admission.admitted and admission.removed == 1

    def test_moving_an_entry_is_not_removing_it(self, data: Path) -> None:
        _runs(data, 5, read=["world/staging.md"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        moved = (job.worktree / "world" / "staging.md").read_text().splitlines()[-1]
        (job.worktree / "world" / "staging.md").unlink()
        (job.worktree / "world" / "infra.md").write_text(f"# infra\n\n{moved}\n")
        index = (job.worktree / INDEX).read_text().replace("world/staging", "world/infra")
        (job.worktree / INDEX).write_text(index)
        git.commit("dream: move", cwd=job.worktree)
        admission = admit(data, job)
        assert admission.admitted, admission.refusals

    def test_an_executors_scratch_file_is_not_memory(self, data: Path) -> None:
        """pi writes APPEND_SYSTEM.md into its work directory — a dream's worktree.
        Measured: the first real dream was refused nine times over it."""
        job = start_memory_job(data, "dream").value
        assert job is not None
        (job.worktree / "APPEND_SYSTEM.md").write_text("# context\n\n- memory: a skill\n")
        git.commit("dream: with a stray", cwd=job.worktree)
        assert admit(data, job).admitted
        assert merge_memory_job(data, job).success
        assert not (data / "memory" / "APPEND_SYSTEM.md").exists()  # never committed

    def test_rewording_a_used_entry_with_its_sources_is_an_update(self, data: Path) -> None:
        """Measured: four dreams in five were refused for updating used entries."""
        _runs(data, 5, read=["world/staging.md"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "world" / "staging.md"
        path.write_text(
            path.read_text().replace(
                "- Staging database lives on db-2 [source: task:b;",
                "- The staging database is on db-2 (moved from db-1) [source: task:b; source: task:c;",
            )
        )
        git.commit("dream: reword", cwd=job.worktree)
        admission = admit(data, job)
        assert admission.admitted, admission.refusals
        assert admission.removed == 0

    def test_a_rewording_that_drops_the_source_is_a_removal(self, data: Path) -> None:
        _runs(data, 5, read=["world/staging.md"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "world" / "staging.md"
        path.write_text(
            path.read_text().replace(
                "Staging database lives on db-2 [source: task:b;",
                "Staging is on db-2 [source: task:z;",
            )
        )
        git.commit("dream: lose provenance", cwd=job.worktree)
        assert not admit(data, job).admitted

    def test_a_pinned_entry_cannot_be_reworded(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(path.read_text().replace("Never deploy on Friday", "Avoid Friday deploys"))
        git.commit("dream: soften a pin", cwd=job.worktree)
        refusals = admit(data, job).refusals
        assert any("pinned" in r for r in refusals)

    def test_a_broken_shape_is_refused(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        (job.worktree / "world" / "loose.md").write_text("# loose\n\n- no source here\n")
        git.commit("dream: break", cwd=job.worktree)
        refusals = "\n".join(admit(data, job).refusals)
        assert "not linked from MEMORY.md" in refusals and "has no source" in refusals


class TestUsage:
    def test_counts_only_the_recent_window(self, data: Path) -> None:
        runlog.append(data, "task_start", "old")
        runlog.append(data, "memory_used", "old", injected=["world/x.md: old"], read=[])
        _runs(data, 3, read=["world/staging.md"])
        injected, read, runs = usage(data, runs=3)
        assert runs == 3 and read["world/staging.md"] == 1 and not injected


class TestGoal:
    def test_goal_names_transcripts_pins_and_budget(self, data: Path) -> None:
        transcripts = data / "workspace" / "transcripts"
        transcripts.mkdir(parents=True)
        (transcripts / "t1.jsonl").write_text("{}")
        goal = build_maintenance_goal("dream", data)
        assert "t1.jsonl" in goal
        assert "Never deploy on Friday" in goal  # pinned, listed as untouchable
        assert "2000" in goal
        assert "Forget nothing this time" in goal  # not enough history yet

    def test_unused_entries_are_offered_once_history_exists(self, data: Path) -> None:
        _runs(data, 100, read=["procedures/deploy.md"])
        goal = build_maintenance_goal("dream", data)
        assert "Staging database lives on db-2" in goal.split("Forget")[1]
        assert read_index(data)


class TestTrial:
    """An admitted dream is tried on paired tasks before it merges."""

    def _effect(
        self,
        pairs: int,
        wins: int,
        losses: int,
        calls: float,
        cs: tuple[float, float] | None = None,
    ) -> dict:
        from lrd.capabilities.evolution import _binom_two_sided

        n = wins + losses
        effect = {
            "pairs": pairs,
            "verified_branch_only": wins,
            "verified_baseline_only": losses,
            "tool_calls_pct": calls,
            "verified_p": _binom_two_sided(wins, n) if n else None,
        }
        if cs:
            effect["cs95_pct"] = list(cs)
        return effect

    def test_cost_is_decided_on_its_interval(self) -> None:
        """A point estimate from 20 pairs moves a task at a time; the interval
        says when there is enough to decide, and until then the trial runs on."""
        from lrd.capabilities.maintenance import decide_trial

        assert decide_trial(self._effect(20, 0, 0, -18.0, (-30.0, -4.0)), 20)[0] == "merge"
        assert decide_trial(self._effect(20, 0, 0, 25.0, (8.0, 44.0)), 20)[0] == "discard"
        # +3.9% with an interval either side of the 5% line: not yet
        assert decide_trial(self._effect(20, 0, 0, 3.9, (-12.0, 22.0)), 20) is None
        assert decide_trial(self._effect(59, 0, 0, 3.9, (-6.0, 15.0)), 20) is None
        # At three times the minimum the point estimate decides, as before
        assert decide_trial(self._effect(60, 0, 0, 3.9, (-5.0, 13.0)), 20)[0] == "merge"
        assert decide_trial(self._effect(60, 0, 0, 7.0, (-2.0, 16.0)), 20)[0] == "discard"
        # Run 5's dream 2: wins +12/-4 (not significant), +10% calls whose
        # interval reaches below zero — kept, not discarded on the point estimate
        assert decide_trial(self._effect(60, 12, 4, 10.1, (-0.6, 21.9)), 20)[0] == "merge"
        # but proven costlier still loses, wins or not
        assert decide_trial(self._effect(60, 3, 1, 25.0, (8.0, 40.0)), 20)[0] == "discard"
        # ...but a thin lean is not enough before the cap
        assert decide_trial(self._effect(20, 1, 0, 15.0, (-9.0, 39.0)), 20) is None
        # Correctness still comes first, interval or not
        assert decide_trial(self._effect(20, 0, 1, -20.0, (-30.0, -10.0)), 20)[0] == "discard"
        assert decide_trial(self._effect(20, 13, 0, 30.0, (10.0, 50.0)), 20)[0] == "merge"

    def test_the_decision_rule(self) -> None:
        from lrd.capabilities.maintenance import decide_trial

        assert decide_trial(None, 20) is None
        assert decide_trial(self._effect(19, 0, 0, 0.0), 20) is None
        # The two lab runs' dreams. Run 1 won 4 pairs to 1 — not significant —
        # and cost 30% more calls; run 2 tied and cost 14% more. Both discarded.
        assert decide_trial(self._effect(120, 4, 1, 30.4), 20)[0] == "discard"
        assert decide_trial(self._effect(120, 3, 3, 14.0), 20)[0] == "discard"
        # A real correctness gain is worth its cost
        assert decide_trial(self._effect(40, 9, 0, 30.0), 20)[0] == "merge"
        assert decide_trial(self._effect(20, 0, 1, -20.0), 20)[0] == "discard"
        assert decide_trial(self._effect(20, 0, 0, 3.0), 20)[0] == "merge"

    def _dream(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text() + "- Roll back by image tag [source: task:c; added: 2026-10-07]\n"
        )
        git.commit("dream: add", cwd=job.worktree)
        opened = merge_memory_job(data, job, trigger="task:d1", trial_pairs=20)
        assert opened.success and opened.value is not None and opened.value.trial == "memory:d1"

    def test_an_admitted_dream_goes_to_trial_not_main(self, data: Path) -> None:
        from lrd.capabilities.maintenance import load_trial

        self._dream(data)
        trial = load_trial(data)
        assert trial is not None and trial.name == "memory:d1"
        assert "image tag" in (trial.worktree / "procedures" / "deploy.md").read_text()
        assert not any("image tag" in e.text for e in entries(data))  # main untouched
        # No second dream while one is being tried
        assert not start_memory_job(data, "dream").success

    def test_a_passed_trial_merges(self, data: Path) -> None:
        from lrd.capabilities.maintenance import close_trial, load_trial

        self._dream(data)
        assert close_trial(data, "merge", "not worse").value == "merged"
        assert any("image tag" in e.text for e in entries(data))
        assert load_trial(data) is None
        assert start_memory_job(data, "dream").success
        (event,) = runlog.read(data, "memory_trial")
        assert event["verdict"] == "merged"

    def test_a_failed_trial_is_archived_not_deleted(self, data: Path) -> None:
        from lrd.capabilities.maintenance import close_trial, load_trial

        self._dream(data)
        assert close_trial(data, "discard", "costs more").value == "discarded"
        assert not any("image tag" in e.text for e in entries(data))
        assert load_trial(data) is None
        branches = git._run_git("branch", cwd=data / "memory").stdout
        assert "archive/mem-" in branches and "mem/trial" not in branches

    def test_a_dream_that_changes_nothing_merges_without_a_trial(self, data: Path) -> None:
        from lrd.capabilities.maintenance import load_trial

        job = start_memory_job(data, "dream").value
        assert job is not None
        merged = merge_memory_job(data, job, trial_pairs=20)
        assert merged.success and merged.value is not None and not merged.value.trial
        assert load_trial(data) is None


class TestAGateSAnswerIsNotALesson:
    """A literal a verifier checks for, newly written into memory, is the gate's
    answer turned into a lesson: every later run reads it, every later gate
    passes for the wrong reason."""

    def test_writing_one_is_refused(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "world" / "staging.md"
        path.write_text(path.read_text() + "- The answer is 4187 [source: task:c]\n")
        git.commit("dream: test", cwd=job.worktree)
        admission = admit(data, job, gate_values=["4187"])
        assert not admission.admitted and "'4187'" in admission.refusals[0]

    def test_one_memory_already_held_is_not_the_dream_s(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        assert admit(data, job, gate_values=["db-2"]).admitted


class TestADreamSeesWhichRunsFailed:
    """Handed transcripts and nothing else, a dream could not tell a run that
    passed its check from one that booked the wrong slot with confidence."""

    def test_each_transcript_carries_its_verdict(self, data: Path) -> None:
        transcripts = data / "workspace" / "transcripts"
        transcripts.mkdir(parents=True)
        for tid in ("t-ok", "t-bad", "t-none"):
            (transcripts / f"{tid}.jsonl").write_text("{}\n")
        runlog.append(data, "outcome", "t-ok", verified=True)
        runlog.append(data, "gate_failed", "t-bad", output="FAIL: the slot breaks a rule\n")
        runlog.append(data, "outcome", "t-bad", verified=False)
        runlog.append(data, "outcome", "t-none", verified=None)

        goal = build_maintenance_goal("dream", data)
        assert "t-ok.jsonl — passed its check" in goal
        assert "t-bad.jsonl — FAILED its check: FAIL: the slot breaks a rule" in goal
        assert "t-none.jsonl\n" in goal


class TestADreamReadsRunsMadeWithTheMemoryItRevises:
    """During a trial the delivered run uses main's memory and the arm under
    trial is not kept, so the next dream read runs made without the memory it
    was revising — and learned a lesson about the trial's empty control arm."""

    def test_runs_from_before_the_last_merge_are_left_out(self, data: Path) -> None:
        transcripts = data / "workspace" / "transcripts"
        transcripts.mkdir(parents=True)
        runlog.append(data, "task_start", "t-old")
        runlog.append(data, "memory_merged", "d1")
        runlog.append(data, "task_start", "t-new")
        for tid in ("t-old", "t-new"):
            (transcripts / f"{tid}.jsonl").write_text("{}\n")
        goal = build_maintenance_goal("dream", data)
        assert "t-new.jsonl" in goal and "t-old.jsonl" not in goal
        assert "only runs made with the memory as it is now" in goal

    def test_before_any_merge_every_run_counts(self, data: Path) -> None:
        transcripts = data / "workspace" / "transcripts"
        transcripts.mkdir(parents=True)
        runlog.append(data, "task_start", "t-old")
        (transcripts / "t-old.jsonl").write_text("{}\n")
        assert "t-old.jsonl" in build_maintenance_goal("dream", data)

    def test_a_merge_is_what_is_recorded(self, data: Path) -> None:
        from lrd.capabilities.maintenance import close_trial, memory_changed

        TestTrial()._dream(data)
        assert memory_changed(data) == ""  # under trial, main has not changed
        close_trial(data, "merge", "not worse")
        assert memory_changed(data)


class TestMemoryHasABudget:
    """Four dreams added 38 entries and removed none: nothing could make
    memory shrink, so inert lessons stayed for good."""

    def _grow(self, job_dir: Path, chars: int) -> None:
        path = job_dir / "world" / "staging.md"
        path.write_text(path.read_text() + f"- {'x' * chars} [source: task:c]\n")
        git.commit("dream: grow", cwd=job_dir)

    def test_growing_past_it_is_refused(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        self._grow(job.worktree, 400)
        admission = admit(data, job, budget=500)
        assert not admission.admitted and "over the 500 budget" in admission.refusals[0]

    def test_shrinking_while_still_over_is_allowed(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        _rewrite(job.worktree, "world/staging.md", keep=[])
        assert admit(data, job, budget=10).admitted

    def test_under_a_trial_a_used_entry_may_be_cut(self, data: Path) -> None:
        """Every index line is in use by construction, so without this a dream
        at the budget could never make room. The trial measures the cut."""
        _runs(data, 3, read=["world/staging.md"])
        job = start_memory_job(data, "dream").value
        assert job is not None
        _rewrite(job.worktree, "world/staging.md", keep=[])
        assert not admit(data, job).admitted
        assert admit(data, job, trial=True).admitted

    def test_the_dream_is_shown_the_budget(self, data: Path) -> None:
        from lrd.capabilities.maintenance import MEMORY_BUDGET

        goal = build_maintenance_goal("dream", data)
        assert f"budget of {MEMORY_BUDGET} characters" in goal
        assert "a command or tool the transcripts show" in goal


class TestADreamThatForgetsToCommit:
    """Admitted on its files, 0 commits ahead, trial skipped, merged nothing:
    measured on a lab run, where the log said "dream merged: +11 entries"."""

    def test_its_work_is_committed_and_tried(self, data: Path) -> None:
        from lrd.capabilities.maintenance import load_trial

        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text() + "- Roll back by tag [source: task:c; added: 2026-10-17]\n"
        )
        opened = merge_memory_job(data, job, trigger="task:d1", trial_pairs=20)
        assert opened.success and opened.value is not None and opened.value.trial == "memory:d1"
        trial = load_trial(data)
        assert trial is not None
        assert "Roll back by tag" in (trial.worktree / "procedures" / "deploy.md").read_text()

    def test_without_a_trial_it_is_merged_for_real(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text() + "- Roll back by tag [source: task:c; added: 2026-10-17]\n"
        )
        assert merge_memory_job(data, job).success
        assert any("Roll back by tag" in e.text for e in entries(data))


class TestEditRowsBeforeLessons:
    """`dream_rows` (on by default since run 6): the dream tabulates evidence first."""

    def test_only_when_asked(self, data: Path) -> None:
        assert "Tabulate before you write" not in build_maintenance_goal("dream", data)
        goal = build_maintenance_goal("dream", data, rows=True)
        assert "Tabulate before you write" in goal and "confounded" in goal


class TestADreamChecksItsOwnShape:
    """Six dreams in seven were refused for shape on one lab run: an index line
    without `[[link]]`, a sub-bullet read as an entry with no source. A dream
    now runs admission's own check, as its verifier, with a retry to fix it."""

    def test_the_check_reads_a_worktree(self, data: Path) -> None:
        import subprocess
        import sys

        job = start_memory_job(data, "dream").value
        assert job is not None
        check = [sys.executable, "-m", "lrd", "memory", "check", "--dir", "."]
        assert subprocess.run(check, cwd=job.worktree, capture_output=True).returncode == 0
        (job.worktree / "MEMORY.md").write_text(
            (job.worktree / "MEMORY.md").read_text() + "- a lesson with no source\n"
        )
        bad = subprocess.run(check, cwd=job.worktree, capture_output=True, text=True)
        assert bad.returncode == 1 and "no source" in bad.stdout

    def test_a_queued_dream_carries_it(self, tmp_path: Path) -> None:
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir()
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        daemon = AgentDaemon(data, DaemonConfig(dream_every=1, enable_maintenance=True))
        daemon._goals_processed = 1
        daemon._maybe_queue_maintenance()
        (dream,) = [t for t in daemon._bbs.get_all_tasks() if t.source == "maintenance:dream"]
        assert dream.verifier.endswith("-m lrd memory check --dir .")
