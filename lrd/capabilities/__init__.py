"""Layer 2: Capabilities - What the agent can do."""

from lrd.capabilities.create import CreateResult, PersonaSpec, create_instance
from lrd.capabilities.evolution import (
    Experiment,
    kill_experiment,
    load_experiments,
    merge_experiment,
    propose_experiment,
)
from lrd.capabilities.index import load_index, rebuild_index, search_index
from lrd.capabilities.lineage import (
    Lineage,
    LineageChild,
    LineageFramework,
    LineageParent,
    add_child,
    get_ancestry,
    get_lineage_tree,
    load_lineage,
    save_lineage,
)
from lrd.capabilities.maintenance import (
    MemoryJob,
    build_maintenance_goal,
    merge_memory_job,
    start_memory_job,
)
from lrd.capabilities.memory import (
    Entry,
    add_entry,
    entries,
    format_memory_commit,
    problems,
    read_index,
    remove_entry,
    retrieve,
    search,
)
from lrd.capabilities.skills import (
    create_skill,
    install_core_skills,
    load_skills,
    stage_skills,
    usable_skills,
)
from lrd.capabilities.update import (
    ContributeResult,
    UpdateResult,
    UpdateStatus,
    add_root_remote,
    check_updates,
    contribute,
    pull_updates,
)

__all__ = [
    # Memory
    "Entry",
    "add_entry",
    "entries",
    "format_memory_commit",
    "problems",
    "read_index",
    "remove_entry",
    "retrieve",
    "search",
    # Maintenance (worktree-isolated memory jobs)
    "MemoryJob",
    "start_memory_job",
    "merge_memory_job",
    "build_maintenance_goal",
    # Evolution (branch experiments, LLM-judged merges)
    "Experiment",
    "propose_experiment",
    "load_experiments",
    "merge_experiment",
    "kill_experiment",
    # Skills
    "load_skills",
    "create_skill",
    "install_core_skills",
    "stage_skills",
    "usable_skills",
    # Index
    "rebuild_index",
    "load_index",
    "search_index",
    # Create
    "create_instance",
    "CreateResult",
    "PersonaSpec",
    # Lineage
    "Lineage",
    "LineageParent",
    "LineageChild",
    "LineageFramework",
    "load_lineage",
    "save_lineage",
    "add_child",
    "get_lineage_tree",
    "get_ancestry",
    # Update
    "UpdateStatus",
    "UpdateResult",
    "ContributeResult",
    "check_updates",
    "pull_updates",
    "contribute",
    "add_root_remote",
]
