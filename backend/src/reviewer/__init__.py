"""AI Code Review Assistant backend."""

# Bump when prompts, checks, retrieval or validation change in a way that makes
# results incomparable. It is part of the uniqueness key for review runs, so a
# bump also allows an already reviewed revision to be reviewed again.
ANALYSIS_VERSION = "2026.12.1"
