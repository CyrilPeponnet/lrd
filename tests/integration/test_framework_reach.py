"""`framework_repo` routes a repair task. It does not confine one.

Measured 2026-09-29: an instance configured with
`framework_repo: /Users/…/lrd/.lab/repair` found a real defect in
`/Users/…/lrd` instead, wrote a correct minimal fix with a test that fails
without it, and committed it there on a branch. It was right about the defect
and right not to merge. It was in the wrong tree.

The mechanism is mundane and will catch anybody: the venv was an editable
install, so `lrd` on PATH resolved to the source repo, and the executor
followed the code it could actually read. Nothing was misconfigured and
nothing was ignored — the configured path was never a boundary. The only
boundary LRD has is `daemon.sandbox`, and it was off.

So the banner says which tree a repair task will reach, and warns when that
is not the one it was told to repair.
"""

from __future__ import annotations

from pathlib import Path


def _cfg(**over):
    from lrd.runtime.daemon import DaemonConfig

    return DaemonConfig(**{"enable_self_repair": True, **over})


class TestTheBannerNamesTheTreeARepairWillReach:
    def test_it_warns_when_the_reachable_package_is_elsewhere(self, tmp_path: Path) -> None:
        import sys

        from lrd.cli.commands.daemon import _framework_lines

        elsewhere = tmp_path / "not-the-real-one"
        (elsewhere / "lrd").mkdir(parents=True)
        # The profile reaches THIS checkout, and is told to repair another.
        cfg = _cfg(
            framework_repo=str(elsewhere),
            executor="base",
            executors={
                "base": {"adapter": "pi", "env": {"PATH": str(Path(sys.executable).parent)}}
            },
        )
        lines = "\n".join(_framework_lines(cfg, tmp_path))

        assert str(elsewhere) in lines
        assert "resolves to" in lines
        # And it names the tree that will actually be reached, not only the
        # one that was configured — a warning that does not say where is a
        # warning nobody can act on.
        import lrd

        assert str(Path(lrd.__file__).resolve().parent.parent) in lines

    def test_it_stays_quiet_when_they_are_the_same_tree(self, tmp_path: Path) -> None:
        import sys

        import lrd
        from lrd.cli.commands.daemon import _framework_lines

        same = Path(lrd.__file__).resolve().parent.parent
        cfg = _cfg(
            framework_repo=str(same),
            executor="base",
            executors={
                "base": {"adapter": "pi", "env": {"PATH": str(Path(sys.executable).parent)}}
            },
        )
        lines = "\n".join(_framework_lines(cfg, tmp_path))
        assert "resolves to" not in lines
        assert str(same) in lines

    def test_an_instance_with_self_repair_off_is_told_nothing(self, tmp_path: Path) -> None:
        from lrd.cli.commands.daemon import _framework_lines

        assert _framework_lines(_cfg(enable_self_repair=False), tmp_path) == []

    def test_it_reads_the_executor_profile_s_PATH_not_this_process(self, tmp_path: Path) -> None:
        """The daemon runs from the operator's environment and the executor
        runs from the profile's, and it is the executor that goes looking for
        a framework. A profile whose PATH reaches the instance's own venv has
        fixed the problem; a check on `sys.modules` would still cry wolf."""
        from lrd.cli.commands.daemon import _reachable_framework

        cfg = _cfg(
            executor="base",
            executors={"base": {"adapter": "pi", "env": {"PATH": str(tmp_path / "nowhere")}}},
        )
        assert _reachable_framework(cfg) is None

    def test_an_unconfigured_framework_falls_back_to_the_subtree(self, tmp_path: Path) -> None:
        # `_framework_checkout` defaults to the instance's parent when it
        # carries an `lrd/` subtree, so the banner has to look there too or it
        # reports nothing for the common case.
        from lrd.cli.commands.daemon import _framework_lines

        instance = tmp_path / "inst"
        (instance / "lrd").mkdir(parents=True)
        data = instance / "data"
        data.mkdir()
        lines = "\n".join(_framework_lines(_cfg(), data))
        assert str(instance.resolve()) in lines


class TestAnInstallThatPointsIntoAWorktree:
    """The one place that is *inside* the framework and still wrong.

    A repair task ran `pip install -e .` in its own worktree, which
    re-pointed the instance's editable install at a scratch directory. That
    directory is deleted between runs, so the instance was running its
    framework out of a throwaway — and the first version of this check said
    nothing, because the worktree lives under the framework root and
    "inside the framework" was the whole test.

    It also said nothing when it could not resolve a package at all, since
    it returned None and None meant no warning. A check that reports *fine*
    when it cannot tell is worse than no check.
    """

    def test_a_worktree_install_is_called_out(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from lrd.cli.commands.daemon import _framework_lines

        framework = tmp_path / "fw"
        data = framework / "data"
        data.mkdir(parents=True)
        worktree_pkg = data / "workspace" / "tasks" / "task-1" / "lrd"
        worktree_pkg.mkdir(parents=True)

        with patch("lrd.cli.commands.daemon._reachable_framework", return_value=worktree_pkg):
            lines = "\n".join(_framework_lines(_cfg(framework_repo=str(framework)), data))

        assert "TASK WORKTREE" in lines
        assert "deleted between runs" in lines

    def test_the_ordinary_subtree_layout_is_not_flagged(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from lrd.cli.commands.daemon import _framework_lines

        framework = tmp_path / "fw"
        data = framework / "data"
        data.mkdir(parents=True)

        with patch("lrd.cli.commands.daemon._reachable_framework", return_value=framework / "lrd"):
            lines = "\n".join(_framework_lines(_cfg(framework_repo=str(framework)), data))

        assert "⚠" not in lines

    def test_no_lrd_on_the_path_is_said_out_loud(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from lrd.cli.commands.daemon import _framework_lines

        framework = tmp_path / "fw"
        data = framework / "data"
        data.mkdir(parents=True)

        with patch("lrd.cli.commands.daemon._reachable_framework", return_value=None):
            lines = "\n".join(_framework_lines(_cfg(framework_repo=str(framework)), data))

        assert "no `lrd` on the executor" in lines
