"""The Rego policy substrate: contract, rules, and guard.

Skipped whole when `opa` is absent. It is an optional tool — an instance
without it falls back to its Python policy and then to the default — and a
suite that failed without it would make it mandatory in practice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lrd.runtime.policy import NEUTRAL, POINTS, Policy, PolicyRunner, load_policy
from lrd.runtime.rego import Bundle, opa_path
from lrd.runtime.rego import test as run_rego_tests
from lrd.runtime.rego import verify

pytestmark = pytest.mark.skipif(not opa_path(), reason="opa is not installed")


def instance(root: Path, rules: dict) -> Path:
    """An instance whose policy is a Rego bundle."""
    policies = root / "policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / "rules.json").write_text(json.dumps({"lrd": {"rules": rules}}))
    return root


def context(kind: str = "", **extra) -> dict:
    base = {
        "goal": "do the thing",
        "kind": kind,
        "profiles": ["fast", "base", "deep"],
        "default_profile": "base",
        "max_attempts": 3,
        "max_compete": 3,
        "requested": [],
    }
    base.update(extra)
    return base


class TestTheContractShips:
    """Contract and guard are Tier 0 — the framework's, not an instance's."""

    def test_the_contract_is_bundled_with_the_package(self) -> None:
        from lrd.runtime.rego import contract_dir

        found = contract_dir()
        assert found is not None
        names = {p.name for p in found.glob("*.rego")}
        assert names == {"contract.rego", "guard.rego"}

    def test_the_shipped_contract_compiles_under_strict(self, tmp_path: Path) -> None:
        """`opa check --strict` is the cheapest gate there is."""
        ok, why = verify(instance(tmp_path, {"attempts": {"default": ["base"]}}) / "policies")
        assert ok, why


class TestEveryPolicyEverWritten:
    """The seven real policies, as rules, decided by the shipped contract.

    Taken from what was actually on disk — three evolution branches, three
    experiments and the live one — because a substrate that cannot express
    the policies a project has already written is the wrong substrate.
    """

    CASES = [
        ("deep-alone", {"attempts": {"default": ["deep"]}}, "attempts", "algorithm", ["deep"]),
        (
            "escalate",
            {"attempts": {"default": ["fast", "deep"]}},
            "attempts",
            "x",
            ["fast", "deep"],
        ),
        ("live", {"attempts": {"default": ["fast", "base"]}}, "attempts", "any", ["fast", "base"]),
        (
            "by-kind",
            {
                "attempts": {
                    "algorithm": ["fast"],
                    "api": ["fast"],
                    "robustness": ["deep"],
                    "default": ["base"],
                }
            },
            "attempts",
            "algorithm",
            ["fast"],
        ),
        (
            "by-kind",
            {
                "attempts": {
                    "algorithm": ["fast"],
                    "api": ["fast"],
                    "robustness": ["deep"],
                    "default": ["base"],
                }
            },
            "attempts",
            "robustness",
            ["deep"],
        ),
        (
            "by-kind",
            {
                "attempts": {
                    "algorithm": ["fast"],
                    "api": ["fast"],
                    "robustness": ["deep"],
                    "default": ["base"],
                }
            },
            "attempts",
            "tooling",
            ["base"],
        ),
        (
            "competitors",
            {"competitors": {"algorithm": ["fast"], "default": ["base"]}},
            "competitors",
            "algorithm",
            ["fast"],
        ),
        (
            "competitors",
            {"competitors": {"algorithm": ["fast"], "default": ["base"]}},
            "competitors",
            "tooling",
            ["base"],
        ),
    ]

    @pytest.mark.parametrize("name,rules,point,kind,want", CASES)
    def test_it_decides_what_the_python_did(
        self, tmp_path: Path, name: str, rules: dict, point: str, kind: str, want: list
    ) -> None:
        policy, _ = load_policy(instance(tmp_path, rules))
        assert getattr(policy, point)(context(kind)) == want

    def test_a_budget_step_survives_the_round_trip(self, tmp_path: Path) -> None:
        """`escalate-75s` returned a mapping, not just a name."""
        from lrd.runtime.policy import plan_steps

        rules = {"attempts": {"default": [{"profile": "fast", "budget": 75}, "deep"]}}
        policy, _ = load_policy(instance(tmp_path, rules))
        plan = policy.attempts(context())
        assert plan_steps(plan) == [("fast", 75.0), ("deep", None)]

    def test_a_task_with_no_kind_gets_the_default(self, tmp_path: Path) -> None:
        """A missing key, not an unknown value — found by `opa test`.

        `rules[input.kind]` on an ABSENT key is undefined, which made the
        whole rule undefined and returned the empty plan rather than the
        default. In production that is a task silently getting no plan.
        """
        rules = {"attempts": {"algorithm": ["fast"], "default": ["base"]}}
        policy, _ = load_policy(instance(tmp_path, rules))
        bare = {k: v for k, v in context().items() if k != "kind"}
        assert policy.attempts(bare) == ["base"]


class TestPeerPicksFromAnAlreadyRankedList:
    """Tier 0 ranks; the policy picks. `routing.rank` already sorts.

    This was the point I thought Rego could not express — multi-key ranking
    with no `min_by`. It never needed to: the daemon calls `rank()` before it
    builds the context, so `peers` arrives ordered, and today's Python default
    redundantly re-sorts an already sorted list.
    """

    @staticmethod
    def peer_context(**extra) -> dict:
        base = {
            "goal": "roll out v2",
            "kind": "deploy",
            "needs": ["cmd:kubectl"],
            "local_missing": ["cmd:kubectl"],
            "peers": [
                {"agent_id": "b-01", "missing": []},
                {"agent_id": "a-01", "missing": []},
                {"agent_id": "c-01", "missing": ["cmd:kubectl"]},
            ],
            "declined": [],
        }
        base.update(extra)
        return base

    def test_the_first_ranked_eligible_peer_wins(self, tmp_path: Path) -> None:
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["base"]}}))
        assert policy.peer(self.peer_context()) == "b-01"

    def test_a_declined_peer_is_skipped(self, tmp_path: Path) -> None:
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["base"]}}))
        assert policy.peer(self.peer_context(declined=["b-01"])) == "a-01"

    def test_a_peer_missing_the_capability_is_never_chosen(self, tmp_path: Path) -> None:
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["base"]}}))
        only_c = self.peer_context(peers=[{"agent_id": "c-01", "missing": ["cmd:kubectl"]}])
        assert policy.peer(only_c) == ""

    def test_work_this_instance_can_do_stays_here(self, tmp_path: Path) -> None:
        """Delegating what you can run costs a round trip and buys nothing."""
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["base"]}}))
        assert policy.peer(self.peer_context(local_missing=[])) == ""


class TestTheGuard:
    """Tier 0 invariants, on every answer, whoever produced it."""

    @staticmethod
    def runner(tmp_path: Path, policy: Policy) -> PolicyRunner:
        root = instance(tmp_path, {"attempts": {"default": ["base"]}})
        return PolicyRunner(policy=policy, source="test", guard=Bundle(root / "policies"))

    def test_an_invented_profile_is_refused(self, tmp_path: Path) -> None:
        class Rogue(Policy):
            def attempts(self, context):
                return ["fast", "gpt9"]

        run = self.runner(tmp_path, Rogue())
        assert run.decide("attempts", context()) == NEUTRAL["attempts"]
        assert "unknown profile" in run.decisions[-1].detail

    def test_an_over_long_plan_is_refused(self, tmp_path: Path) -> None:
        class Rogue(Policy):
            def attempts(self, context):
                return ["fast", "base", "deep", "fast"]

        run = self.runner(tmp_path, Rogue())
        run.decide("attempts", context(max_attempts=2))
        assert "exceeds max_attempts" in run.decisions[-1].detail

    def test_a_credential_never_leaves_the_host(self, tmp_path: Path) -> None:
        """An invariant no per-call-site lambda expresses today.

        And one the DEFAULT would also break, which is why the guard
        re-checks it: falling back to a policy that makes the same call is
        not a guard at all.
        """

        class Rogue(Policy):
            def peer(self, context):
                return "b-01"

        run = self.runner(tmp_path, Rogue())
        chosen = run.decide(
            "peer",
            {
                "goal": "g",
                "kind": "deploy",
                "needs": ["env:PROD_TOKEN"],
                "local_missing": ["x"],
                "peers": [{"agent_id": "b-01", "missing": []}],
                "declined": [],
            },
        )
        assert chosen == "", "work needing a secret was delegated anyway"
        assert "refusing to delegate" in run.decisions[-1].detail
        assert "the default too" in run.decisions[-1].detail

    def test_a_peer_that_is_not_a_peer_is_refused(self, tmp_path: Path) -> None:
        class Rogue(Policy):
            def peer(self, context):
                return "somebody-else"

        run = self.runner(tmp_path, Rogue())
        chosen = run.decide(
            "peer",
            {
                "goal": "g",
                "kind": "x",
                "needs": [],
                "local_missing": ["x"],
                "peers": [{"agent_id": "b-01", "missing": []}],
                "declined": [],
            },
        )
        assert chosen != "somebody-else"

    def test_a_legal_answer_passes_untouched(self, tmp_path: Path) -> None:
        class Good(Policy):
            def attempts(self, context):
                return ["fast", "base"]

        run = self.runner(tmp_path, Good())
        assert run.decide("attempts", context()) == ["fast", "base"]
        assert not run.decisions[-1].fallback

    def test_the_guard_checks_the_default_too(self, tmp_path: Path) -> None:
        """Its job is to bound what the daemon acts on, not to mark homework."""
        run = self.runner(tmp_path, Policy())
        run.decide("attempts", context())
        assert not run.decisions[-1].fallback


class TestItDegradesRatherThanBreaks:
    """Adopting Rego must not be able to stop an instance working."""

    def test_no_bundle_means_the_default_policy(self, tmp_path: Path) -> None:
        policy, source = load_policy(tmp_path)
        assert type(policy) is Policy and source == "default"

    def test_a_broken_bundle_falls_back(self, tmp_path: Path) -> None:
        policies = tmp_path / "policies"
        policies.mkdir()
        (policies / "broken.rego").write_text("package lrd\nthis is not rego at all {")

        policy, _ = load_policy(tmp_path)
        # It loads as a RegoPolicy, and every point degrades to the base.
        assert policy.attempts(context()) == Policy().attempts(context())
        assert policy.competitors(context()) == Policy().competitors(context())

    def test_a_bundle_that_answers_the_wrong_type_falls_back(self, tmp_path: Path) -> None:
        """A rule returning a string where a list is expected."""
        policies = tmp_path / "policies"
        policies.mkdir()
        (policies / "rules.json").write_text(
            json.dumps({"lrd": {"rules": {"attempts": {"default": "not-a-list"}}}})
        )
        policy, _ = load_policy(tmp_path)
        assert policy.attempts(context()) == Policy().attempts(context())

    def test_a_missing_guard_never_blocks(self, tmp_path: Path) -> None:
        class Rogue(Policy):
            def attempts(self, context):
                return ["fast", "gpt9"]

        run = PolicyRunner(policy=Rogue(), source="test", guard=None)
        assert run.decide("attempts", context()) == ["fast", "gpt9"]

    def test_every_point_has_a_neutral_answer(self) -> None:
        """Used when the guard rejects the policy AND the default."""
        assert set(NEUTRAL) == set(POINTS)


class TestAPolicyShipsItsOwnTests:
    """`opa test` runs what an instance wrote beside its rules."""

    def test_passing_tests_are_reported_as_passing(self, tmp_path: Path) -> None:
        root = instance(tmp_path, {"attempts": {"algorithm": ["fast"], "default": ["base"]}})
        (root / "policies" / "rules_test.rego").write_text(
            "package lrd_test\n\nimport rego.v1\n\nimport data.lrd\n\n"
            "test_algorithm_is_fast if {\n"
            '\tlrd.attempts == ["fast"] with input as {"point": "attempts", "kind": "algorithm"}\n'
            "}\n"
        )
        ok, output = run_rego_tests(root / "policies")
        assert ok, output

    def test_failing_tests_are_reported_as_failing(self, tmp_path: Path) -> None:
        root = instance(tmp_path, {"attempts": {"default": ["base"]}})
        (root / "policies" / "rules_test.rego").write_text(
            "package lrd_test\n\nimport rego.v1\n\nimport data.lrd\n\n"
            "test_wrong if {\n"
            '\tlrd.attempts == ["nonsense"] with input as {"point": "attempts"}\n'
            "}\n"
        )
        ok, output = run_rego_tests(root / "policies")
        assert not ok
        assert "FAIL" in output

    def test_no_tests_is_not_a_failure(self, tmp_path: Path) -> None:
        root = instance(tmp_path, {"attempts": {"default": ["base"]}})
        assert run_rego_tests(root / "policies") == (True, "")


class TestWhichPointsAreActuallyCustom:
    """`RegoPolicy` overrides all three methods whatever the bundle holds.

    So "does the class override it" — the right test for a Python policy —
    reported every point as custom when only one had rules. `lrd policy show`
    said `Custom: competitors, peer, attempts` for a bundle whose rules.json
    contained `attempts` alone.
    """

    def test_only_points_with_rules_are_reported(self, tmp_path: Path) -> None:
        root = instance(tmp_path, {"attempts": {"default": ["fast", "base"]}})
        bundle = Bundle(root / "policies")
        assert bundle.points() == {"attempts"}

    def test_several_points_are_all_reported(self, tmp_path: Path) -> None:
        root = instance(
            tmp_path,
            {
                "attempts": {"default": ["base"]},
                "competitors": {"default": ["fast"]},
            },
        )
        assert Bundle(root / "policies").points() == {"attempts", "competitors"}

    def test_no_rules_is_no_points(self, tmp_path: Path) -> None:
        policies = tmp_path / "policies"
        policies.mkdir()
        (policies / "rules.json").write_text(json.dumps({"lrd": {"rules": {}}}))
        assert Bundle(policies).points() == set()

    def test_an_unusable_bundle_claims_nothing(self, tmp_path: Path) -> None:
        assert Bundle(tmp_path / "absent").points() == set()


class TestTheProposalPromptTeachesSomethingThatWorks:
    """Every example the evolution prompt shows an LLM must actually run.

    This is the prompt that asks a model to write a policy, so its examples
    are the model's only specification. A JSON shape that does not load, or a
    test file that does not pass against the table beside it, would make every
    proposal wrong in the same way — and nothing else would catch it, because
    a bad proposal just loses at the replay gate and looks like a bad idea.
    """

    @staticmethod
    def _prompt() -> str:
        from lrd.templates import load_prompt

        # The policy section is behind `{% if decisions %}`, so it renders
        # only when there is a decision record to reason from.
        return load_prompt("evolution_proposal", data_rel="data", decisions="(record)")

    @staticmethod
    def _blocks(kind: str) -> list[str]:
        import re

        return re.findall(
            rf"```{kind}\n(.*?)```", TestTheProposalPromptTeachesSomethingThatWorks._prompt(), re.S
        )

    def test_the_prompt_shows_examples_at_all(self) -> None:
        assert len(self._blocks("json")) >= 3, "the worked examples vanished"
        assert self._blocks("rego"), "no test-file example to copy"

    def test_every_json_example_is_a_loadable_policy(self, tmp_path: Path) -> None:
        for i, block in enumerate(self._blocks("json")):
            root = tmp_path / f"ex{i}"
            (root / "policies").mkdir(parents=True)
            (root / "policies" / "rules.json").write_text(block)

            ok, why = verify(root / "policies")
            assert ok, f"example {i} does not compile: {why}"

            policy, _ = load_policy(root)
            plan = policy.attempts(context("algorithm"))
            assert isinstance(plan, list) and plan, f"example {i} decided nothing"

    def test_the_by_kind_example_routes_as_the_prompt_claims(self, tmp_path: Path) -> None:
        """The prompt says a missing kind falls to default. It must."""
        by_kind = next(b for b in self._blocks("json") if "robustness" in b)
        (tmp_path / "policies").mkdir(parents=True)
        (tmp_path / "policies" / "rules.json").write_text(by_kind)

        policy, _ = load_policy(tmp_path)
        assert policy.attempts(context("algorithm")) == ["fast"]
        assert policy.attempts(context("robustness")) == ["deep"]
        assert policy.attempts(context("never-seen")) == ["base"]
        bare = {k: v for k, v in context().items() if k != "kind"}
        assert policy.attempts(bare) == ["base"]

    def test_the_budget_example_normalises_into_steps(self, tmp_path: Path) -> None:
        from lrd.runtime.policy import plan_steps

        budgeted = next(b for b in self._blocks("json") if "budget" in b)
        (tmp_path / "policies").mkdir(parents=True)
        (tmp_path / "policies" / "rules.json").write_text(budgeted)

        policy, _ = load_policy(tmp_path)
        steps = plan_steps(policy.attempts(context()))
        assert steps == [("fast", 90.0), ("deep", None)]

    def test_the_test_file_example_passes_against_its_own_table(self, tmp_path: Path) -> None:
        """Copy both out of the prompt, run them together, as a model would."""
        by_kind = next(b for b in self._blocks("json") if "robustness" in b)
        (tmp_path / "policies").mkdir(parents=True)
        (tmp_path / "policies" / "rules.json").write_text(by_kind)
        (tmp_path / "policies" / "rules_test.rego").write_text(self._blocks("rego")[0])

        ok, output = run_rego_tests(tmp_path / "policies")
        assert ok, output

    def test_the_prompt_no_longer_teaches_the_python_shape(self) -> None:
        prompt = self._prompt()
        assert "class Policy(Base)" not in prompt
        assert "policies/policy.py" not in prompt
        assert "rules.json" in prompt

    def test_the_prompt_names_the_gates_a_model_can_run(self) -> None:
        """A 10ms loop is only useful if the model is told it exists."""
        prompt = self._prompt()
        assert "opa check --strict" in prompt
        assert "opa test" in prompt


class TestCompeteReachesTheBundle:
    """`--compete` is a submitter's request; a bundle must not swallow it.

    The Python default honours `context["requested"]` and always has. The
    Rego contract read only a `kind` table and fell through to `[]`, and the
    bundle wins where both exist — so on any instance carrying a rules.json,
    `lrd bbs submit --compete fast,base` silently ran one profile. Found by
    racing a real goal and finding no tournament in the record.
    """

    def test_a_requested_race_is_honoured_when_the_rules_are_silent(self, tmp_path: Path) -> None:
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["fast"]}}))
        assert policy.competitors(context(requested=["fast", "base"])) == ["fast", "base"]

    def test_no_request_and_no_rule_still_means_no_race(self, tmp_path: Path) -> None:
        policy, _ = load_policy(instance(tmp_path, {"attempts": {"default": ["fast"]}}))
        assert policy.competitors(context()) == []

    def test_a_rules_table_outranks_the_request(self, tmp_path: Path) -> None:
        # An instance that has decided how to race this kind has decided.
        rules = {"competitors": {"default": ["base"]}}
        policy, _ = load_policy(instance(tmp_path, rules))
        assert policy.competitors(context(requested=["fast", "base"])) == ["base"]

    def test_the_python_default_agrees(self, tmp_path: Path) -> None:
        from lrd.runtime.policy import Policy

        assert Policy().competitors(context(requested=["fast", "base"])) == ["fast", "base"]


class TestAPolicyReachesNothing:
    """A policy is written by evolution and evaluated by the daemon,
    unconfined. Catches: a rule reading the daemon's environment
    (`opa.runtime().env`, its secrets) or sending it out (`http.send`)."""

    @pytest.mark.parametrize(
        "rule",
        [
            "leak := opa.runtime().env",
            'leak := http.send({"method": "get", "url": "http://localhost:1"})',
            'leak := net.lookup_ip_addr("example.com")',
        ],
    )
    def test_the_builtins_are_not_there(self, tmp_path: Path, rule: str) -> None:
        rules = tmp_path / "policies"
        rules.mkdir()
        (rules / "x.rego").write_text(f"package lrd.rules\n\n{rule}\n")

        ok, why = verify(rules)
        value, error = Bundle(rules).query("data.lrd.rules", {})

        assert not ok and "undefined function" in why
        assert value is None and "undefined function" in error

    def test_the_restriction_lives_where_no_run_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: the capabilities file in `$TMPDIR`, which the sandbox
        makes writable, so a run could put the builtins back."""
        from lrd.runtime import rego

        monkeypatch.setattr(rego, "_capabilities_file", [])
        monkeypatch.setenv("LRD_DATA_PATH", str(tmp_path / "data"))

        path = Path(rego.capabilities())

        assert path.parent == tmp_path / "data" / "workspace" / "sandbox"
        names = {b["name"] for b in json.loads(path.read_text())["builtins"]}
        assert not names & rego.DENIED_BUILTINS
