"""LRD - A self-evolving agent orchestrator driving commodity executors.

Layers:
- core: Base primitives (no LRD dependencies)
- identity: Agent identity, signing, trust
- capabilities: Memory, skills, graph, index, lineage
- engine: Executor interface + adapters, Evaluator
- runtime: Orchestrator daemon, retrieval, state
- federation: Task queue (BBS), connectors, Matrix (optional)
"""

__version__ = "0.8.10"
