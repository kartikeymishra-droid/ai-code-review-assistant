"""A short description of the project, so the reviewer knows the environment a change lands in.

Files the pull request itself changes are left out: an author must not be able to write the
rules their own change is judged by. What remains is still untrusted text.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

# Guidance first, because the budget is spent in this order.
PROJECT_FILES = (
    "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "pyproject.toml", "requirements.txt",
    ".python-version", "README.md", "README.rst",
)  # fmt: skip
MAX_CHARS_PER_FILE = 3_000
MAX_FOLDERS = 60


@dataclass
class ProjectContext:
    folders: list[str] = field(default_factory=list)  # folders that hold Python files
    documents: list[tuple[str, str]] = field(default_factory=list)  # (path, start of the text)


def build_project_context(
    paths: set[str], changed: set[str], read: Callable[[str], str | None], budget: int
) -> ProjectContext:
    context = ProjectContext()
    if budget <= 0:
        return context
    folders = {str(PurePosixPath(p).parent) for p in paths if p.endswith(".py")}
    for folder in sorted(folders, key=lambda f: (f.count("/"), f))[:MAX_FOLDERS]:
        if len(folder) > budget:
            break
        budget -= len(folder)
        context.folders.append(folder)
    for path in PROJECT_FILES:
        if budget <= 0:
            break
        if path not in paths or path in changed:
            continue
        text = (read(path) or "").strip()[: min(MAX_CHARS_PER_FILE, budget)]
        if text:
            budget -= len(text)
            context.documents.append((path, text))
    return context
