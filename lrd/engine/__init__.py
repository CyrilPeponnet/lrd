"""LRD Engine Layer - Executor abstraction for the three-actor architecture.

The engine layer provides a generic interface for task execution. It sits
between the orchestrator (LRD core) and the actual execution mechanism
(Claude Code, raw API, or custom executors).

Architecture:
    ┌─────────────────┐
    │   Orchestrator   │  The brain. Decides what needs doing.
    │   (LRD core)    │
    └────────┬────────┘
             │  goal + context + skills
             ▼
    ┌─────────────────┐
    │    Executor     │  The hands. Does the thing.
    │   (Swappable)   │  <- This layer
    └────────┬────────┘
             │  result
             ▼
    ┌─────────────────┐
    │   Evaluator     │  The critic. Was it good?
    │   (LLM call)    │
    └─────────────────┘

Exports:
    - Executor: Abstract base class for all executors
    - ExecutorResult: Standardized execution output
    - Evaluator: Abstract base class for evaluators
    - Evaluation: Evaluation result with learnings
    - ExecutorEvaluator: Evaluator that uses executors for evaluation
    - get_executor: Factory function to get executor by name
"""

from lrd.engine.base import Executor, ExecutorResult
from lrd.engine.evaluator import (
    Evaluation,
    Evaluator,
    ExecutorEvaluator,
)
from lrd.engine.executors import get_executor

__all__ = [
    "Executor",
    "ExecutorResult",
    "Evaluator",
    "Evaluation",
    "ExecutorEvaluator",
    "get_executor",
]
