# 7. The model reviews independently, but knows the project

**Problem.** A reviewer that starts from the author's story, or from another tool's results, tends to
agree with them. A reviewer that sees only a diff misses what depends on the project around it.

**Decision.** The model forms its own opinion:
- It sees the environment first, then the code, and the author's title and description last, as claims to check.
- It is not told what the fixed checks found. Results are merged only after both have finished.
- It reports every defect it can support, not only the worst ones.

It also gets context: project guidance (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, README), dependencies,
folder layout, and the code the change deleted. Files the pull request itself changes are left out,
because authors must not write the rules their own change is judged by. If GitHub cut the file list short,
we cannot tell which files those are, so no project context is sent.

**Consequences.** Each model call is up to `MAX_PROJECT_CONTEXT_CHARS` longer, and a review reads up to
eight more files from GitHub. Asking for more findings can also bring more false ones. The evidence checks
of ADR 5 still apply, but only an evaluation on a real model can show the balance. That has not been run.
Callers of a changed function are not looked up; only its tests and what it calls are.
