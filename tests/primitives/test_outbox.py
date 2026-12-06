"""A run's outbox: what it asks the daemon to do (`core.outbox`).

The run writes it; the daemon reads it unconfined. So reading follows
nothing: a link in place of the outbox would have the daemon delete what
it points at, a FIFO would hang it.
"""

import os
from pathlib import Path

import pytest

from lrd.core import outbox


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    box = outbox.for_work_dir(tmp_path, tmp_path / "workspace" / "tasks" / "t-1")
    box.mkdir(parents=True)
    monkeypatch.setenv(outbox.ENV, str(box))
    return box


class TestPutAndDrain:
    def test_a_request_comes_back_once_in_order(self, box: Path) -> None:
        assert outbox.put("memory.add", {"text": "a"}).success
        assert outbox.put("fleet.send", {"to": "b"}).success

        assert [k for k, _ in outbox.drain(box)] == ["memory.add", "fleet.send"]
        assert outbox.drain(box) == []

    def test_no_outbox_no_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(outbox.ENV, raising=False)

        assert not outbox.put("memory.add", {}).success

    def test_a_kind_is_area_dot_verb(self, box: Path) -> None:
        assert not outbox.put("../x", {}).success
        (box / "Bad Kind.x.json").write_text("{}")
        (box / "plain.json").write_text("{}")

        assert outbox.drain(box) == []
        assert not any(box.iterdir())


class TestNothingIsFollowed:
    def test_an_outbox_turned_into_a_link_deletes_nothing(self, box: Path, tmp_path: Path) -> None:
        """Catches: the daemon unlinking every file in whatever directory the
        outbox was pointed at (the identity keys, in the review)."""
        keys = tmp_path / "keys"
        keys.mkdir()
        (keys / "id_ed25519").write_text("secret")
        box.rmdir()
        box.symlink_to(keys)

        assert outbox.drain(box) == []
        assert (keys / "id_ed25519").read_text() == "secret"
        assert not box.exists()

    def test_links_fifos_and_directories_are_dropped_unread(
        self, box: Path, tmp_path: Path
    ) -> None:
        kept = tmp_path / "kept"
        kept.write_text('{"text": "x"}')
        (box / "memory.add.a.json").symlink_to(kept)
        os.mkfifo(box / "memory.add.b.json")
        (box / "memory.add.c.json").mkdir()
        (box / "memory.add.d.json").write_text("[1]")
        (box / "memory.add.e.json").write_text("x" * (outbox.LIMIT + 1))

        assert outbox.drain(box) == []
        assert not any(box.iterdir())
        assert kept.exists()
