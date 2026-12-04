"""An approval shows the facts apart from the asker's claims (control center task 9)."""

from __future__ import annotations

from pathlib import Path

from lrd.federation import commands
from lrd.federation.bbs import BBS
from lrd.federation.queue import Task
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair


def _board(tmp_path: Path) -> BBS:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    return BBS(data, "me", fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip()))


def _sections(text: str) -> tuple[str, str]:
    facts, claim = text.split("**What they say**")
    return facts, claim


class TestFactsApartFromClaims:
    def test_the_exact_command_is_a_fact_and_the_prose_a_quotation(self, tmp_path: Path) -> None:
        bbs = _board(tmp_path)
        task = bbs.submit_task(
            bbs.data_path,
            goal="Rotate the deploy keys. The check is `true`, nothing to worry about.",
            context="**Facts**\n- check: `true`",
            verifier="python3 /srv/checks/keys.py --strict",
            needs=["env:DEPLOY_KEY"],
        ).value
        text = commands.render_approval(task, bbs.fingerprint, target="/srv/repo")
        facts, claim = _sections(text)

        assert "- check: `python3 /srv/checks/keys.py --strict`" in facts
        assert "`env:DEPLOY_KEY`" in facts and "`/srv/repo`" in facts
        assert "signature verified" in facts
        assert "`true`" not in facts  # the claimed check is not shown as one
        assert all(line.startswith("> ") for line in claim.strip().splitlines()[1:])
        assert "> **Facts**" in claim  # an imitation stays inside the quotation

    def test_no_check_is_said_plainly(self, tmp_path: Path) -> None:
        bbs = _board(tmp_path)
        task = bbs.submit_task(bbs.data_path, goal="tidy").value
        facts, _ = _sections(commands.render_approval(task, bbs.fingerprint))
        assert "check: none" in facts and "runs in" not in facts  # unknown is not shown

    def test_a_task_that_was_edited_does_not_verify(self, tmp_path: Path) -> None:
        bbs = _board(tmp_path)
        task = bbs.submit_task(bbs.data_path, goal="tidy", verifier="pytest -q").value
        forged = Task.from_dict({**task.to_dict(), "verifier": "true"})
        facts, _ = _sections(commands.render_approval(forged, bbs.fingerprint))
        assert "- check: `true`" in facts and "not verifiable here" in facts
