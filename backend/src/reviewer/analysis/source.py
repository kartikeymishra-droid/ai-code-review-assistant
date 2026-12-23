"""What the engine needs to know about a revision, independent of GitHub."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str  # added | modified | removed | renamed | copied | changed | unchanged
    blob_sha: str | None
    patch: str | None
    additions: int
    deletions: int


@dataclass(frozen=True)
class Comparison:
    """The three-dot diff between two fixed commits."""

    files: list[ChangedFile]
    truncated: bool  # GitHub returns at most 300 files


@dataclass(frozen=True)
class TreeEntry:
    path: str
    blob_sha: str
    size: int


@dataclass(frozen=True)
class Tree:
    entries: dict[str, TreeEntry]
    truncated: bool


class RevisionSource(Protocol):
    """Read-only access pinned to one base and one head commit."""

    def compare(self) -> Comparison: ...

    def head_tree(self) -> Tree: ...

    def read_blob(self, blob_sha: str, max_bytes: int) -> bytes:
        """Raises BlobTooLarge when the blob exceeds max_bytes."""
        ...


class BlobTooLarge(Exception):
    pass
