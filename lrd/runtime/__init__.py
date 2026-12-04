"""Layer 3: Runtime - How the agent executes.

v0.5 Architecture: Three-Actor Model
- Orchestrator (daemon): Manages tasks, builds context, routes results
- Executor (engine layer): Executes goals (Claude Code, API, custom)
- Evaluator (engine layer): Assesses results, extracts learnings
"""

# Engine layer re-exports
from lrd.engine import (
    Evaluation,
    Evaluator,
    Executor,
    ExecutorEvaluator,
    ExecutorResult,
    get_executor,
)

# Daemon (the main orchestrator)
from lrd.runtime.daemon import AgentDaemon, DaemonConfig, run_daemon
from lrd.runtime.errors import find_similar_failures, handle_failure

__all__ = [
    # Engine layer
    "Executor",
    "ExecutorResult",
    "Evaluator",
    "Evaluation",
    "ExecutorEvaluator",
    "get_executor",
    # Daemon
    "AgentDaemon",
    "DaemonConfig",
    "run_daemon",
    # Errors
    "handle_failure",
    "find_similar_failures",
]
