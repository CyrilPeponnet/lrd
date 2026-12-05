"""Keeping the instance's state in git, and a copy of it elsewhere.

A mixin of `AgentDaemon`. The board, trust, people and run log live on the
`state` branch (`core/staterepo.py`); their writers never commit, so the
daemon snapshots on a cadence and once more on shutdown. Memory a confined
run wrote is committed on the same cadence: no `.git` is writable inside the
sandbox. With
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
        # What confined runs asked memory to record: memory is not writable in
        # the sandbox, so `lrd memory add` there leaves a request in the spool,
        # recorded here with `add_entry`'s checks (`memory.commit_pending`).
        from lrd.capabilities.memory import commit_pending

        async with self._memory_lock:
            committed = await asyncio.to_thread(commit_pending, self.data_path)
        if not committed.success:
            self._degraded("commit memory", RuntimeError(committed.error))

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
        if (result.error or "").startswith(instance_remote.SUPERSEDED):
            self._superseded_by_remote()
        # Retried every quiet period; said once per distinct error, so an
        # unreachable remote is one warning and not one every 30 seconds.
        if result.error != self._last_push_error:
            self._last_push_error = result.error or ""
            self._degraded(
                "push the instance", RuntimeError(result.error), event="instance_push_failed"
            )

    def _superseded_by_remote(self: AgentDaemon) -> None:
        """Another host pushed this instance: stop taking work, and say so.

        Retrying cannot help, and working on would only grow a copy nobody
        will see: every task here becomes a commit the remote will refuse.
        Tasks in flight finish; nothing new is claimed. A person decides which
        host is the instance (`lrd daemon --stop` here, or on the other one).
        """
        if self._superseded:
            return
        self._superseded = True
        from lrd.core.console import err

        err(
            "Another host is running this instance: it pushed commits this host does "
            "not have. No new task will start here. Stop this daemon "
            "(`lrd daemon --stop`) and keep the other, or stop the other and "
            "re-clone here."
        )
        self._degraded(
            "keep running here",
            RuntimeError("another host pushed this instance"),
            event="instance_superseded",
        )

    def _refuses_stale_start(self: AgentDaemon) -> str:
        """Why this host must not start, or "" when it may.

        The likely mistake after a move: the old host's daemon started again.
        Its copy is behind the remote, and running it would fork the instance.
        An unreachable remote does not block a start; it is said, not guessed.
        """
        target = self._push_target()
        if target is None or self.config.start_behind_remote:
            return ""
        home, url = target
        moved = instance_remote.moved_on(home, url)
        if not moved.success:
            from lrd.core.console import warn

            warn(f"Could not check the instance remote, starting anyway: {moved.error}")
            return ""
        if not moved.value:
            return ""
        return (
            f"Error: this instance moved on elsewhere. The remote ({url}) has commits on "
            f"{', '.join(moved.value)} that this host does not, so another host ran it "
            "after this copy was last pushed. Starting here would fork it. Clone it again "
            "(`lrd clone`), or pass --force to start anyway."
        )
