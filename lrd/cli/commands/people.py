"""`lrd people` — people this instance answers to, and the accounts they use.

A person is a fleet member reached through a surface (a chat, the CLI)
instead of a git remote. `add` gives them a role, `code` is what a surface
does when an unknown account first appears, and `link` is the operator
approving that code. Until an account is linked it can do nothing.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, json_out, nothing, ok

group(
    "people",
    help="People this instance answers to, and their linked accounts",
    examples=(
        "lrd people add cyril --role operator",
        "lrd people code owui:42",
        "lrd people link 3f2a9c1e cyril",
    ),
)


def _trust(args: argparse.Namespace, person_id: str, role: str) -> None:
    """Mirror the person as a trust entry, as a peer is: one trust system."""
    from lrd.federation.bbs import BBS, TrustLevel
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent = load_agent(data_path / "agent.md")
    level = TrustLevel.DELEGATED if role == "operator" else TrustLevel.TRUSTED
    BBS(data_path, agent.name, agent.fingerprint).set_trust(
        person_id, "", level, note=f"person, {role}"
    )


@command(
    "people list",
    help="Who is known here, their role and linked accounts",
    args=[arg("--json", action="store_true", help="Machine-readable output")],
)
def cmd_people_list(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from lrd.federation import people

    everyone = people.everyone(args.data_path)
    if getattr(args, "json", False):
        return json_out([asdict(p) for p in everyone])
    if not everyone:
        return nothing("Nobody yet — `lrd people add <name> --role operator`.")
    for p in everyone:
        approves = f" · approves {', '.join(p.may_approve)}" if p.may_approve else ""
        accounts = ", ".join(p.accounts) or "no linked account"
        print(f"{p.person_id}  {p.role}{approves}  [{accounts}]")
    return 0


@command(
    "people add",
    operator_only=True,
    help="Add a person, or change their role",
    args=[
        arg("name", help="Name; stored as person:<name>"),
        arg("--role", default="member", choices=["operator", "member"]),
        arg("--may-approve", help="Task kinds this person may approve, comma-separated"),
    ],
)
def cmd_people_add(args: argparse.Namespace) -> int:
    from lrd.cli._format import _split_list
    from lrd.federation import people

    existing = people.get(args.data_path, args.name)
    person = existing or people.Person(person_id=people.person_id(args.name))
    person.role = args.role
    if getattr(args, "may_approve", None):
        person.may_approve = _split_list(args.may_approve)
    saved = people.put(args.data_path, person)
    if not saved.success or saved.value is None:
        err(saved.error or "could not save")
        return 1
    _trust(args, saved.value.person_id, saved.value.role)
    ok(f"{saved.value.person_id} is {saved.value.role}")
    return 0


@command(
    "people remove",
    operator_only=True,
    help="Remove a person and their linked accounts",
    args=[arg("name", help="Name or person:<name>")],
)
def cmd_people_remove(args: argparse.Namespace) -> int:
    from lrd.federation import people

    removed = people.remove(args.data_path, args.name)
    if not removed.success:
        err(removed.error or "could not remove")
        return 1
    ok(f"removed {removed.value}")
    return 0


@command(
    "people code",
    help="Issue a one-time link code for a surface account",
    args=[arg("account", help="The surface identity, e.g. owui:42 or cli:local")],
)
def cmd_people_code(args: argparse.Namespace) -> int:
    from lrd.federation import people

    code = people.issue_code(args.data_path, args.account)
    print(code)
    return 0


@command(
    "people link",
    operator_only=True,
    help="Approve a link code: the account becomes this person's",
    args=[
        arg("code", help="The code the surface showed"),
        arg("name", help="Who the account belongs to"),
    ],
)
def cmd_people_link(args: argparse.Namespace) -> int:
    from lrd.federation import people

    linked = people.link(args.data_path, args.code, args.name)
    if not linked.success or linked.value is None:
        err(linked.error or "could not link")
        return 1
    ok(f"linked to {linked.value.person_id}: {', '.join(linked.value.accounts)}")
    return 0
