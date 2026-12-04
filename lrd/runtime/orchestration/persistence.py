"""Keeping the instance's state on disk in git: the state repo snapshot.

A mixin of `AgentDaemon`. The board, trust, people and run log live in the
state repo (`core/staterepo.py`). Their writers never commit, so the daemon
snapshots on a cadence and once more on shutdown.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from lrd.core import staterepo

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon

#: Seconds between snapshots. A snapshot is `git add -A` plus a commit when
#: something changed; with nothing changed it costs one `git status`.
STATE_SNAPSHOT_INTERVAL = 30.0


class PersistenceMixin:
    async def _maybe_snapshot_state(self: AgentDaemon, force: bool = False) -> None:
        if not force and time.monotonic() - self._last_state_snapshot < STATE_SNAPSHOT_INTERVAL:
            return
        self._last_state_snapshot = time.monotonic()
        result = await asyncio.to_thread(staterepo.snapshot, self.data_path)
        if not result.success:
            raise RuntimeError(result.error)
