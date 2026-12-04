"""People: fleet members reached through a surface rather than a git remote.

A person is a peer with a different transport (docs/DESIGN.md, "People and
surfaces"). Their authority is a trust entry like a peer's; what a trust entry cannot
hold lives here, in `.bbs/people.json`:

- `role` — `operator` (everything) or `member`;
- `may_approve` — task kinds this person may approve; empty is none;
- `accounts` — surface identities linked to the person, `owui:42`, `cli:local`.

An account is linked only by an operator approving a one-time code the
surface issued (`issue_code`, then `link`). A surface login alone is never
authority: an unlinked account reads nothing and does nothing.

People have no keys. Work a person posts is signed by the instance that
received it, with the person in `requested_by` — a signed field, so a task
file cannot claim a requester it was not posted by.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lrd.core.result import Result

PEOPLE_FILE = "people.json"
ROLES = ("operator", "member")
#: A link code is a one-time secret shown on a surface; it should not linger.
CODE_TTL = timedelta(hours=24)


@dataclass
class Person:
    """Someone who may post, answer and decide through a surface."""

    person_id: str  # "person:<name>"
    role: str = "member"
    may_approve: list[str] = field(default_factory=list)
    accounts: list[str] = field(default_factory=list)
    card: dict[str, Any] = field(default_factory=dict)

    @property
    def is_operator(self) -> bool:
        return self.role == "operator"

    def may_approve_kind(self, kind: str) -> bool:
        """May this person approve work of `kind`? Operators may approve anything."""
        return (
            self.is_operator or "*" in self.may_approve or (bool(kind) and kind in self.may_approve)
        )


def _path(data_path: str | Path) -> Path:
    return Path(data_path) / ".bbs" / PEOPLE_FILE


def _load(data_path: str | Path) -> dict[str, Any]:
    path = _path(data_path)
    if not path.exists():
        return {"people": {}, "codes": {}}
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"people": {}, "codes": {}}
    raw.setdefault("people", {})
    raw.setdefault("codes", {})
    return dict(raw)


def _save(data_path: str | Path, raw: dict[str, Any]) -> None:
    path = _path(data_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2, sort_keys=True))
    tmp.rename(path)


def person_id(name: str) -> str:
    """`cyril` → `person:cyril`; an id already in that form is returned as is."""
    return name if name.startswith("person:") else f"person:{name}"


def everyone(data_path: str | Path) -> list[Person]:
    """Every person, in id order."""
    people = _load(data_path)["people"]
    return [Person(person_id=pid, **record) for pid, record in sorted(people.items())]


def get(data_path: str | Path, pid: str) -> Person | None:
    record = _load(data_path)["people"].get(person_id(pid))
    return Person(person_id=person_id(pid), **record) if record is not None else None


def who(data_path: str | Path, account: str) -> Person | None:
    """The person an account is linked to, or None for an unlinked account."""
    return next((p for p in everyone(data_path) if account in p.accounts), None)


def put(data_path: str | Path, person: Person) -> Result[Person]:
    """Add or update a person. Role must be one of `ROLES`."""
    if person.role not in ROLES:
        return Result.fail(f"role must be one of {', '.join(ROLES)}, not {person.role!r}")
    person.person_id = person_id(person.person_id)
    raw = _load(data_path)
    record = asdict(person)
    record.pop("person_id")
    raw["people"][person.person_id] = record
    _save(data_path, raw)
    return Result.ok(person)


def remove(data_path: str | Path, pid: str) -> Result[str]:
    raw = _load(data_path)
    if raw["people"].pop(person_id(pid), None) is None:
        return Result.fail(f"no such person: {person_id(pid)}")
    _save(data_path, raw)
    return Result.ok(person_id(pid))


def issue_code(data_path: str | Path, account: str) -> str:
    """A one-time code a surface shows to `account`, for an operator to approve."""
    raw = _load(data_path)
    code = secrets.token_hex(4)
    raw["codes"][code] = {"account": account, "issued_at": datetime.now(UTC).isoformat()}
    _save(data_path, raw)
    return code


def link(data_path: str | Path, code: str, pid: str) -> Result[Person]:
    """Link the account behind `code` to person `pid`. The caller is the operator.

    The code is spent whether or not it was still fresh. An account belongs to
    one person: linking it moves it.
    """
    raw = _load(data_path)
    issued = raw["codes"].pop(code, None)
    _save(data_path, raw)
    if issued is None:
        return Result.fail(f"no such link code: {code}")
    try:
        when = datetime.fromisoformat(str(issued.get("issued_at", "")))
    except ValueError:
        when = datetime.min.replace(tzinfo=UTC)
    if datetime.now(UTC) - when > CODE_TTL:
        return Result.fail(f"link code {code} expired; ask for a new one")
    person = get(data_path, pid)
    if person is None:
        return Result.fail(f"no such person: {person_id(pid)} — add them first")
    account = str(issued["account"])
    for other in everyone(data_path):
        if account in other.accounts and other.person_id != person.person_id:
            other.accounts.remove(account)
            put(data_path, other)
    if account not in person.accounts:
        person.accounts.append(account)
    return put(data_path, person)
