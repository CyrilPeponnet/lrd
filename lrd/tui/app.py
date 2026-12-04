"""The two views: a live board, and a transcript browser.

One app with screens rather than two commands, because they are one workflow:
you watch the board, something finishes, you read what it did. A separate
`lrd transcript <id>` would make you copy an id between two programs.

The theme is the CLI's, token for token (`lrd/cli/ui.py`), so a state is the
same colour here as in `lrd bbs tasks list`. A second palette would be a
second thing to learn.
"""

from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.reactive import reactive
from textual.screen import Screen
from textual.widgets import (
    ContentSwitcher,
    DataTable,
    Footer,
    Header,
    Label,
    ListItem,
    ListView,
    Markdown,
    Static,
    TextArea,
)

from lrd.tui.data import Board, BoardTask, Step, load_board, load_steps

#: Matches `lrd/core/console.py`'s theme. Textual takes CSS colours rather
#: than rich style names, so the names are shared but the values are spelled
#: out — and a mismatch here shows up as a state that is one colour in the
#: CLI and another in the TUI.
STATE_COLOURS = {
    "pending": "yellow",
    "approved": "cyan",
    "running": "dodgerblue",
    "awaiting_peer": "magenta",
    "completed": "green",
    "failed": "red",
    "rejected": "grey54",
}

KIND_COLOURS = {
    "tool_call": "cyan",
    "tool_result": "grey62",
    "thinking": "magenta",
    "message": "white",
    "result": "green",
    "error": "red",
}

CSS = """
Screen { background: $surface; }

#summary {
    height: auto;
    padding: 0 1;
    background: $panel;
    color: $text;
}

#board { height: 1fr; }

#steps { width: 44%; border-right: solid $primary-background; }
#detail { width: 1fr; }

#step-header {
    height: auto;
    padding: 0 1;
    background: $panel;
}

ListView { background: $surface; }
ListItem { padding: 0 1; }
"""


class BoardScreen(Screen[None]):
    """Every task, grouped by where it is, refreshed while you watch.

    Read-only. Approving from here would put a second writer on a board the
    daemon is already polling, and this project has fixed that class of bug
    twice already.
    """

    BINDINGS = [
        Binding("r", "refresh", "Refresh"),
        Binding("enter", "open_transcript", "Transcript"),
        Binding("f", "cycle_filter", "Filter"),
        Binding("q", "app.quit", "Quit"),
    ]

    board: reactive[Board | None] = reactive(None)

    def __init__(self, data_path: Path, interval: float) -> None:
        super().__init__()
        self.data_path = data_path
        self.interval = interval
        self._filter: str | None = None
        self._order: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="summary")
        table: DataTable[str] = DataTable(id="board", cursor_type="row", zebra_stripes=True)
        yield table
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#board", DataTable)
        table.add_columns("state", "age", "task", "goal / result", "from", "executor")
        self.action_refresh()
        # A poll rather than a filesystem watch: the board is a directory tree
        # the daemon rewrites constantly, and a watcher would fire far more
        # often than a person can read.
        self.set_interval(self.interval, self.action_refresh)

    def action_refresh(self) -> None:
        board = load_board(self.data_path)
        self.board = board
        self._paint(board)

    def action_cycle_filter(self) -> None:
        """No filter -> only what is live -> only what failed -> no filter."""
        cycle = [None, "live", "failed"]
        self._filter = cycle[(cycle.index(self._filter) + 1) % len(cycle)]
        if self.board is not None:
            self._paint(self.board)

    def _visible(self, board: Board) -> list[BoardTask]:
        if self._filter == "live":
            return [
                t
                for t in board.tasks
                if t.state in ("running", "awaiting_peer", "approved", "pending")
            ]
        if self._filter == "failed":
            return [t for t in board.tasks if t.state in ("failed", "rejected")]
        return board.tasks

    def _paint(self, board: Board) -> None:
        counts = "  ".join(
            f"[{STATE_COLOURS.get(state, 'white')}]{state} {board.counts[state]}[/]"
            for state in board.counts
        )
        daemon = "[green]daemon running[/]" if board.daemon_running else "[grey54]daemon stopped[/]"
        shown = f"  [grey54](filter: {self._filter})[/]" if self._filter else ""
        self.query_one("#summary", Static).update(
            f"{daemon}   {counts}   [grey54]{len(board.tasks)} tasks[/]{shown}"
        )

        table = self.query_one("#board", DataTable)
        # Keep the cursor on the same task across a refresh; re-reading every
        # second and snapping to the top would make the view unusable.
        selected = self._selected_id()
        table.clear()
        self._order = []
        for task in self._visible(board):
            colour = STATE_COLOURS.get(task.state, "white")
            mark = " ⇢" if task.delegated else ""
            # Cells below the state are text somebody ELSE wrote, so they go
            # in as `Text`, which is rendered rather than parsed. Markup —
            # even escaped — is the wrong tool here: a goal reading
            # `[fix] the parser` is a tag, and `rich.markup.escape` does not
            # save you from `[{"type": ...}` either, which textual's stricter
            # parser rejects outright. Found by opening a real transcript: one
            # tool result began `[== DIFF ===` and took the whole screen down.
            table.add_row(
                f"[{colour}]{task.state}{mark}[/]",
                task.age,
                Text(task.task_id.removeprefix("task-")[:19]),
                # A closed row is worth its result, not the goal its reader
                # wrote. Open rows have no result yet, so they keep the goal.
                (
                    Text(task.headline[:56], style="grey70")
                    if task.headline
                    else Text(task.goal[:56])
                ),
                Text(task.submitter or task.source),
                Text(task.executor) if task.executor else Text("—", style="grey54"),
            )
            self._order.append(task.task_id)
        if selected in self._order:
            table.move_cursor(row=self._order.index(selected))

    def _selected_id(self) -> str | None:
        table = self.query_one("#board", DataTable)
        row = table.cursor_row
        if row is None or not (0 <= row < len(self._order)):
            return None
        return self._order[row]

    def action_open_transcript(self) -> None:
        task_id = self._selected_id()
        if task_id:
            self.app.push_screen(TranscriptScreen(self.data_path, task_id))

    @on(DataTable.RowSelected)
    def _row_selected(self, _event: DataTable.RowSelected) -> None:
        self.action_open_transcript()


class TranscriptScreen(Screen[None]):
    """A transcript as a list of turns, not 1,840 lines of scrollback.

    The steps are on the left and the selected one's body on the right,
    because the thing you actually want is usually one tool call's arguments
    out of thirty — and those arrive as JSON on a single line, which is why
    `Step.detail` pretty-prints them.
    """

    BINDINGS = [
        Binding("escape", "app.pop_screen", "Back"),
        Binding("t", "only_tools", "Tools only"),
        Binding("m", "toggle_raw", "Raw"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self, data_path: Path, task_id: str) -> None:
        super().__init__()
        self.data_path = data_path
        self.task_id = task_id
        self.steps: list[Step] = []
        self._shown: list[Step] = []
        self._tools_only = False
        self._raw = False
        self._current: Step | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="step-header")
        with Horizontal():
            with Vertical(id="steps"):
                yield ListView()
            with ContentSwitcher(id="detail", initial="rendered"):
                # Two panes rather than one: markdown for reading, and the
                # exact bytes for when the rendering is the thing in the way.
                yield Markdown(id="rendered")
                yield TextArea.code_editor("", read_only=True, soft_wrap=True, id="raw")
        yield Footer()

    def on_mount(self) -> None:
        self.steps = load_steps(self.data_path, self.task_id)
        self._populate()

    def action_only_tools(self) -> None:
        self._tools_only = not self._tools_only
        self._populate()

    def _populate(self) -> None:
        self._shown = [s for s in self.steps if not self._tools_only or s.tool]
        listing = self.query_one(ListView)
        listing.clear()
        for step in self._shown:
            colour = KIND_COLOURS.get(step.kind, "white")
            row = Text()
            row.append(f"{step.index:>3} ", style="grey54")
            row.append(f"{step.kind:<12} ", style=colour)
            row.append(step.label)  # never parsed — it is a tool's own output
            listing.append(ListItem(Label(row)))
        counts = f"{len(self._shown)} of {len(self.steps)} steps"
        header = Text()
        header.append(self.task_id, style="bold")
        header.append(f"   {counts}", style="grey54")
        if self._tools_only:
            header.append("  (tool calls only)", style="grey54")
        self.query_one("#step-header", Static).update(header)
        if self._shown:
            listing.index = 0
            self._show(self._shown[0])
        else:
            self._current = None
            self.query_one("#rendered", Markdown).update("No transcript recorded for this task.")
            self.query_one("#raw", TextArea).text = "No transcript recorded for this task."

    def action_toggle_raw(self) -> None:
        """Rendered markdown, or the exact bytes."""
        self._raw = not self._raw
        self.query_one("#detail", ContentSwitcher).current = "raw" if self._raw else "rendered"
        if self._current is not None:
            self._show(self._current)

    def _show(self, step: Step) -> None:
        self._current = step
        if self._raw:
            self.query_one("#raw", TextArea).text = step.detail
        else:
            # `update` is a coroutine on Markdown; the result is awaited by
            # textual, and dropping it here would leave the pane blank.
            self.query_one("#rendered", Markdown).update(step.markdown)

    @on(ListView.Highlighted)
    def _highlighted(self, event: ListView.Highlighted) -> None:
        index = event.list_view.index
        if index is not None and 0 <= index < len(self._shown):
            self._show(self._shown[index])


class LrdApp(App[None]):
    """The application. Board first; a transcript is pushed over it."""

    CSS = CSS
    TITLE = "lrd"

    def __init__(self, data_path: Path, interval: float = 2.0, task_id: str = "") -> None:
        super().__init__()
        self.data_path = data_path
        self.interval = interval
        self.task_id = task_id

    def on_mount(self) -> None:
        self.push_screen(BoardScreen(self.data_path, self.interval))
        # `lrd tui <task-id>` opens straight into a transcript, pushed over
        # the board so Escape still lands somewhere useful.
        if self.task_id:
            self.push_screen(TranscriptScreen(self.data_path, self.task_id))


def run(data_path: str | Path, interval: float = 2.0, task_id: str = "") -> None:
    """Start the application. Blocks until the user quits."""
    LrdApp(Path(data_path), interval=interval, task_id=task_id).run()
