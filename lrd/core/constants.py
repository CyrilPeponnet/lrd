"""Constants for LRD paths and configuration.

Centralizes magic strings and paths used throughout the codebase.
"""

# Directory names relative to data_path
MEMORY_DIR = "memory"
SKILLS_DIR = "skills"
WORKSPACE_DIR = "workspace"
PRIVATE_DIR = "private"
KEYS_DIR = "keys"

# File names
AGENT_FILE = "agent.md"
INDEX_FILE = "index.json"
SKILL_FILE = "SKILL.md"
INSTALLED_SKILLS_FILE = "installed_skills.md"

# Commit types used in memory git commits
COMMIT_TYPES = frozenset(
    {
        "learn",  # An entry added, or an existing one seen again
        "forget",  # An entry removed
        "adopt",  # A peer's procedures taken in
        "migrate",  # The one-time move from the node format
        "dream",  # A dream merged
        "merge",  # Branch merge
        "evolve",  # Evolution branch work
    }
)

# Output limits
MAX_TOOL_OUTPUT_LENGTH = 2000
TRUNCATION_SUFFIX = "\n\n[Output truncated. Use file output for large results.]"

# Token budgets
MAX_HISTORY_TOKENS = 4000
DEFAULT_TOKEN_BUDGET = 8000

# Iteration limits
DEFAULT_MAX_ITERATIONS = 20
MAX_MESSAGE_HISTORY = 40
KEEP_RECENT_MESSAGES = 30
