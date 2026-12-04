"""Evaluate a policy bundle with OPA.

Why Rego rather than the Python it replaces, given the decisions are small:

  - **Hermetic by construction.** Loading the old policy ran it —
    `exec_module` on LLM-authored code inside the daemon — behind an AST walk
    whose own docstring admitted "this is **not a sandbox**". Rego cannot
    import, open a file, or reach the interpreter, so that admission stops
    being true rather than being apologised for.
  - **A 10ms self-correction loop.** `opa check --strict` names the fix for
    most mistakes verbatim ("`if` keyword is required before rule body"), and
    `opa test` runs a policy's own tests. Against a 215-second `make test`,
    an author can iterate thousands of times before a Python gate runs once.
  - **The rules are data.** Every policy ever written here is a lookup from
    `kind` to an ordered list of profiles; as JSON it cannot hold a syntax
    error at all, and layering several files is ordinary bundle loading.

Two directories, deliberately: the CONTRACT and the GUARD ship with the
framework and an instance cannot edit them, while `data/policies/` is what
evolution changes. That is the Tier 0 / Tier 1 line, enforced by which
directory a file sits in rather than by review.

OPA is optional. Without it on PATH an instance falls back to its Python
policy and then to the default, which is the same degradation a missing or
unparsable policy already gets.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Where an instance's evolvable rules live, under its data directory.
BUNDLE_DIR = "policies"

#: How long a single decision may take. Generous: a measured evaluation of the
#: whole bundle is ~10ms, so anything near this is a broken bundle rather than
#: a slow one, and a decision that hangs would stall the daemon's loop.
TIMEOUT = 10.0


def opa_path() -> str:
    """The `opa` binary, or "" when it is not installed."""
    return shutil.which("opa") or ""


def contract_dir() -> Path | None:
    """The framework's own contract and guard — Tier 0, never an instance's."""
    try:
        from importlib.resources import files

        path = Path(str(files("lrd.templates").joinpath("policy")))
        return path if path.is_dir() else None
    except (ImportError, ModuleNotFoundError, TypeError):
        return None


@dataclass
class Bundle:
    """A loadable policy: the framework's contract plus an instance's rules."""

    rules_dir: Path
    contract: Path | None = field(default_factory=contract_dir)

    @property
    def usable(self) -> bool:
        """Is there both a way to evaluate, and something to evaluate?

        Rules may be `.rego` (a rule an instance wrote) or `rules.json` (the
        lookup table, which is what every policy written so far amounts to).
        Either counts; neither present means there is nothing to load.
        """
        if not opa_path() or self.contract is None or not self.rules_dir.is_dir():
            return False
        return any(self.rules_dir.glob("*.rego")) or (self.rules_dir / "rules.json").is_file()

    def _args(self) -> list[str]:
        args = [opa_path(), "eval", "-I", "-f", "raw"]
        if self.contract is not None:
            args += ["-d", str(self.contract)]
        # The instance's half second, so a rule it defines is loaded after the
        # contract — but note OPA merges rather than overrides, and a conflict
        # is an error, which is the behaviour we want: an instance silently
        # replacing the contract is the thing Tier 0 exists to prevent.
        args += ["-d", str(self.rules_dir)]
        return args

    def query(self, path: str, payload: dict[str, Any]) -> tuple[Any, str]:
        """Evaluate one query. Returns (value, error) — never raises.

        A decision that cannot be evaluated is not a reason to stop working,
        so every failure comes back as an error string for the caller to
        record and fall back on.
        """
        if not opa_path():
            return None, "opa is not installed"
        try:
            done = subprocess.run(
                [*self._args(), path],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return None, f"timed out after {TIMEOUT}s"
        except OSError as error:
            return None, str(error)
        if done.returncode != 0:
            return None, (done.stderr or done.stdout).strip()[:400]
        text = done.stdout.strip()
        if not text:
            return None, ""
        try:
            return json.loads(text), ""
        except json.JSONDecodeError:
            return text, ""

    def decide(self, point: str, context: dict[str, Any]) -> tuple[Any, str]:
        """Ask the contract for one decision point."""
        return self.query(f"data.lrd.{point}", {**context, "point": point})

    def points(self) -> set[str]:
        """Which decision points this bundle actually has rules for.

        `RegoPolicy` overrides all three methods whatever the bundle holds, so
        "does the class override it" — the test used for a Python policy — says
        every point is custom even when only one has rules. This asks the
        bundle instead.
        """
        value, error = self.query("data.lrd.rules", {})
        if error or not isinstance(value, dict):
            return set()
        return {str(k) for k in value}

    def check(self, point: str, context: dict[str, Any], choice: Any) -> list[str]:
        """Invariants the answer broke, empty when it is allowed.

        Runs on every decision whoever produced it — including the Python
        default — because the guard's job is to bound what the daemon acts
        on, not to mark a particular author's homework.
        """
        payload = {**context, "point": point, "choice": choice}
        value, error = self.query("data.lrd.guard.deny", payload)
        if error:
            # A guard that cannot run must not block the daemon. It is a
            # second lock; the validate callable at each call site is still
            # the first.
            return []
        return [str(v) for v in value] if isinstance(value, list) else []


def verify(rules_dir: str | Path) -> tuple[bool, str]:
    """Would this bundle load, and does it pass its own tests?

    The replay gate's cheapest predecessor: a bundle that will not compile
    cannot be scored, and saying so takes 10ms against the 215 seconds a test
    run costs.
    """
    bundle = Bundle(Path(rules_dir))
    opa = opa_path()
    if not opa:
        return False, "opa is not installed"
    args = [opa, "check", "--strict"]
    if bundle.contract is not None:
        args.append(str(bundle.contract))
    args.append(str(bundle.rules_dir))
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as error:
        return False, str(error)
    if done.returncode != 0:
        return False, (done.stderr or done.stdout).strip()[:400]
    return True, ""


def test(rules_dir: str | Path) -> tuple[bool, str]:
    """Run whatever `*_test.rego` the instance ships beside its rules."""
    bundle = Bundle(Path(rules_dir))
    opa = opa_path()
    if not opa or not any(Path(rules_dir).glob("*_test.rego")):
        return True, ""
    args = [opa, "test"]
    if bundle.contract is not None:
        args.append(str(bundle.contract))
    args.append(str(bundle.rules_dir))
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT * 3)
    except (subprocess.TimeoutExpired, OSError) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout or done.stderr).strip()[:400]
