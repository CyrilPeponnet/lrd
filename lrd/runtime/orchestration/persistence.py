"""Keeping the instance's state in git, and a copy of it elsewhere.

A mixin of `AgentDaemon`. The board, trust, people and run log live on the
`state` branch (`core/staterepo.py`); their writers never commit, so the
daemon snapshots on a cadence and once more on shutdown. With
`instance_remote` set, every instance branch is pushed there on a debounce
(`core/instance_remote.py`), and once more on shutdown.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING

from lrd.core import instance_remote, instance_repo, staterepo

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

    def _push_target(self: AgentDaemon) -> tuple[Path, str] | None:
        """(instance repo, remote URL), or None when there is nowhere to push."""
        url = self.config.instance_remote
        if not url:
            return None
        fleet = (self.config.connectors.get("fleet") or {}).get("remote", "")
        if fleet and str(fleet).rstrip("/") == url.rstrip("/"):
            # Peers read the fleet remote; this would publish memory and
            # transcripts to all of them.
            if not self._push_refused:
                self._push_refused = True
                self._degraded(
                    "instance push", RuntimeError("instance_remote is the fleet remote; refusing")
                )
            return None
        home = instance_repo.root(self.data_path)
        return (home, url) if home is not None else None

    async def _maybe_push_instance(self: AgentDaemon, force: bool = False) -> None:
        target = self._push_target()
        if target is None:
            return
        home, url = target
        sig = await asyncio.to_thread(instance_remote.signature, home)
        if not force and not self._push_debounce.due(sig, time.monotonic()):
            return
        keep = self.config.push_transcripts
        if keep > 0:
            from lrd.runtime.audit import transcript_working_set

            files = await asyncio.to_thread(transcript_working_set, self.data_path, keep)
            await asyncio.to_thread(instance_remote.snapshot_transcripts, home, files)
        result = await asyncio.to_thread(instance_remote.push, home, url, keep > 0)
        if result.success:
            self._push_debounce.pushed(sig)
            # Not a run-log event: the run log is on `state`, so recording a
            # push would change what was just pushed and schedule the next.
            self._last_push_error = ""
            return
        self._push_debounce.failed(time.monotonic())
        # Retried every quiet period; said once per distinct error, so an
        # unreachable remote is one warning and not one every 30 seconds.
        if result.error != self._last_push_error:
            self._last_push_error = result.error or ""
            self._degraded(
                "push the instance", RuntimeError(result.error), event="instance_push_failed"
            )
