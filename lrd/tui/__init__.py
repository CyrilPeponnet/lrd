"""`lrd tui` — a live board and a transcript browser.

Everything else in the CLI prints and exits, because executors run `lrd ...`
inside tasks and skills document those calls. This is the other surface: for
the things that are either too *live* or too *large* for a dump.

  - **Live.** The daemon polls every second and tasks move through
    pending -> approved -> running -> awaiting_peer -> completed. Every other
    view of that is a photograph.
  - **Large.** `lrd bbs tasks show --transcript --full` prints 1,840 lines on
    a real task. That is not something scrollback makes readable.

`data.py` holds what is shown and imports no textual, so the reading is
testable without a terminal. `app.py` holds the showing.
"""

from lrd.tui.data import Board, BoardTask, Step, load_board, load_steps

__all__ = ["Board", "BoardTask", "Step", "load_board", "load_steps"]
