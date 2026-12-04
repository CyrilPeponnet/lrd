"""Two ways a gate can be quietly wrong, and what the critic says about each.

Measured, not theorised: an instance with no route to a private service
produced its exact figures on retry, having been handed them by the gate it
had just failed. The run read as a success and measured nothing.

The two judgements that matter are the quiet ones. A checker script is the
documented way to keep an answer away from the executor, so naming one must
not itself read as a leak; and a gate that names a heading names a heading,
not an answer.
"""

from __future__ import annotations

from lrd.runtime.verifier import critique, discloses_answer, escapes_workdir, warning


class TestQuiet:
    """Commands that teach an executor nothing it did not already know."""

    def test_a_test_runner_says_nothing(self) -> None:
        for command in ("pytest -q", "make test", "npm test", "go test ./...", "cargo test"):
            assert discloses_answer(command) == [], command

    def test_a_checker_script_is_the_documented_escape_hatch(self) -> None:
        # The answer lives inside the script, which the executor may not read.
        assert discloses_answer("python3 /somewhere/check.py report.md") == []
        assert discloses_answer("/opt/gates/verify.sh out.json") == []

    def test_a_heading_is_not_an_answer(self) -> None:
        assert discloses_answer('grep -q "^## Summary" report.md') == []

    def test_a_flag_or_a_path_is_not_a_value(self) -> None:
        assert discloses_answer("grep -q --fixed-strings -f expected/patterns.txt out") == []

    def test_an_empty_verifier_is_not_a_problem(self) -> None:
        assert discloses_answer("") == []
        assert discloses_answer("   ") == []

    def test_an_unparsable_command_is_reported_as_nothing_to_say(self) -> None:
        # This runs on the submit path; it must never stand between a person
        # and their task.
        assert discloses_answer('grep -q "unbalanced') == []


class TestLeaks:
    """Commands that hand the answer over on the first retry."""

    def test_a_literal_number(self) -> None:
        reasons = discloses_answer('grep -q "4187" report.md')
        assert reasons and "4187" in reasons[0]

    def test_a_literal_phrase(self) -> None:
        assert discloses_answer('rg --quiet "total revenue was 91240" out.txt')

    def test_a_shell_comparison(self) -> None:
        assert discloses_answer('test "$(cat out.txt)" = "42731"')

    def test_a_jq_expression(self) -> None:
        assert discloses_answer('jq -e ".total == 4187" out.json')

    def test_an_inline_script_is_disclosed_whole(self) -> None:
        reasons = discloses_answer('python -c "assert total == 4187"')
        assert reasons and "inline script" in reasons[0]

    def test_a_here_document_carries_its_content(self) -> None:
        assert discloses_answer('diff out.txt <<< "4187"')

    def test_a_clean_command_does_not_launder_a_leaky_one(self) -> None:
        # `pytest -q && grep -q "4187" ...` — the runner allowlist applies to
        # the command it is on, not to everything after the &&.
        assert discloses_answer('pytest -q && grep -q "4187" report.md')


class TestWarning:
    def test_it_names_the_fix(self) -> None:
        line = warning('grep -q "4187" report.md')
        assert "shown to the executor" in line and "script" in line

    def test_nothing_to_say_is_an_empty_line(self) -> None:
        assert warning("pytest -q") == ""


class TestEscapesWorkdir:
    """A gate runs in the task's own worktree, or it grades the wrong tree.

    This is the expensive one, because it does not crash — it returns a
    *verdict*. It took three runs and three memory patterns to see: every
    verifier in a lab experiment began `cd <target_repo> && pytest ...`, so
    the gate graded the shared checkout on `main` instead of each task's
    branch. Correct fixes failed, racing tasks fought over one directory, and
    the instance learned to sync files by hand — faithfully working around a
    gate pointed somewhere else.
    """

    def test_the_shape_that_cost_three_runs(self) -> None:
        reasons = escapes_workdir("cd /srv/repo && python -m pytest test_parse.py -q")
        assert reasons and "/srv/repo" in reasons[0]

    def test_a_relative_cd_stays_inside_and_is_ordinary(self) -> None:
        assert escapes_workdir("cd build && ctest") == []
        assert escapes_workdir("cd ./src && pytest") == []

    def test_parent_traversal_leaves_too(self) -> None:
        assert escapes_workdir("cd ../sibling && npm test")

    def test_a_home_relative_path_leaves(self) -> None:
        assert escapes_workdir("cd ~/elsewhere && make test")

    def test_dash_c_is_the_same_move_by_another_name(self) -> None:
        assert escapes_workdir("git -C /srv/other status")
        assert escapes_workdir("make -C /opt/build test")

    def test_dash_c_into_a_subdirectory_is_fine(self) -> None:
        assert escapes_workdir("make -C build test") == []

    def test_a_plain_command_goes_nowhere(self) -> None:
        assert escapes_workdir("pytest -q") == []
        assert escapes_workdir("") == []

    def test_the_two_checks_are_independent(self) -> None:
        both = 'cd /srv/repo && grep -q "4187" report.md'
        assert len(critique(both)) == 2
        assert len(escapes_workdir(both)) == 1
        assert len(discloses_answer(both)) == 1

    def test_the_warning_names_the_consequence_not_the_rule(self) -> None:
        line = warning("cd /srv/repo && pytest -q")
        assert "different tree" in line


class TestTheValuesThemselves:
    """`disclosed_values` is what the leak checks search durable state for."""

    def test_the_literals_a_matcher_compares_against(self) -> None:
        from lrd.runtime.verifier import disclosed_values

        assert disclosed_values('grep -q "4187" r.md && grep -q "two words" r.md') == [
            "4187",
            "two words",
        ]

    def test_a_checker_script_discloses_nothing(self) -> None:
        from lrd.runtime.verifier import disclosed_values

        assert disclosed_values("python3 /elsewhere/check.py report.md") == []
