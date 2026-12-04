"""Layer 0: Core primitives with zero LRD dependencies."""

from lrd.core.config import get_nested, load_config
from lrd.core.constants import (
    COMMIT_TYPES,
    MAX_TOOL_OUTPUT_LENGTH,
    MEMORY_DIR,
    SKILLS_DIR,
    TRUNCATION_SUFFIX,
    WORKSPACE_DIR,
)
from lrd.core.frontmatter import load_node, save_node
from lrd.core.git import branch, checkout, cherry_pick, commit, log, worktree_add
from lrd.core.keywords import extract_keywords, jaccard_similarity, search_by_keywords
from lrd.core.process import run_command, run_python
from lrd.core.result import Result
from lrd.core.serializable import Serializable
from lrd.core.utils import (
    dataclass_to_dict,
    parse_datetime,
    serialize_datetime,
    truncate,
)
from lrd.core.vault import (
    decrypt_vault,
    derive_age_identity,
    encrypt_vault,
    generate_mnemonic,
    validate_mnemonic,
)

__all__ = [
    # Config
    "load_config",
    "get_nested",
    # Constants
    "MEMORY_DIR",
    "SKILLS_DIR",
    "WORKSPACE_DIR",
    "COMMIT_TYPES",
    "MAX_TOOL_OUTPUT_LENGTH",
    "TRUNCATION_SUFFIX",
    # Frontmatter
    "load_node",
    "save_node",
    # Git
    "commit",
    "log",
    "branch",
    "checkout",
    "cherry_pick",
    "worktree_add",
    # Process
    "run_command",
    "run_python",
    # Keywords
    "extract_keywords",
    "jaccard_similarity",
    "search_by_keywords",
    # Vault
    "derive_age_identity",
    "decrypt_vault",
    "encrypt_vault",
    "generate_mnemonic",
    "validate_mnemonic",
    # Utils
    "parse_datetime",
    "serialize_datetime",
    "dataclass_to_dict",
    "truncate",
    # Types
    "Result",
    "Serializable",
]
