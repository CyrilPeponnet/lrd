"""`replay.episodes(..., limit=N)` — read only the most recent N"""

from lrd.runtime.audit import AuditLog
from lrd.runtime.replay import episodes


def _tape(path, count):
    log = AuditLog(path)
    for i in range(count):
        log.log(
            "decision",
            f"t-{i}",
            point="competitors",
            context={"goal": f"goal {i}", "default_profile": "fast", "requested": ["fast", "deep"]},
            choice=["fast", "deep"],
        )
        log.log(
            "tournament",
            f"t-{i}",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"cost_usd": 0.01}},
                {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.05}},
            ],
        )


def test_limit_keeps_the_most_recent(temp_dir):
    _tape(temp_dir, 6)
    recent = episodes(temp_dir, "competitors", limit=2)
    assert len(recent) == 2
    assert [e.context["goal"] for e in recent] == ["goal 4", "goal 5"]


def test_asking_for_none_gives_none(temp_dir):
    """`found[-0:]` is the whole list — the obvious implementation returns all."""
    _tape(temp_dir, 6)
    assert episodes(temp_dir, "competitors", limit=0) == []


def test_no_limit_reads_everything(temp_dir):
    _tape(temp_dir, 6)
    assert len(episodes(temp_dir, "competitors")) == 6
