"""Builds commits, trees, blobs and diffs from plain directories."""

import difflib
import hashlib
from dataclasses import dataclass
from pathlib import Path

from reviewer.analysis.source import BlobTooLarge, ChangedFile, Comparison, Tree, TreeEntry


def blob_sha(content: bytes) -> str:
    # Same formula as git, so IDs look and behave like real ones.
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    files: dict[str, bytes]

    @property
    def sha(self) -> str:
        digest = hashlib.sha1(usedforsecurity=False)
        for path in sorted(self.files):
            digest.update(f"{path}\0{blob_sha(self.files[path])}\n".encode())
        return digest.hexdigest()

    @classmethod
    def load(cls, directory: Path) -> "Snapshot":
        files: dict[str, bytes] = {}
        for p in sorted(directory.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                # Normalise checkouts that converted line endings.
                files[p.relative_to(directory).as_posix()] = p.read_bytes().replace(b"\r\n", b"\n")
        return cls(files)

    def overlay(self, directory: Path, removed: list[str] | None = None) -> "Snapshot":
        files = {**self.files, **Snapshot.load(directory).files}
        for path in removed or []:
            files.pop(path, None)
        return Snapshot(files)


def make_patch(old: bytes, new: bytes) -> str | None:
    try:
        a, b = old.decode("utf-8"), new.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\0" in a or "\0" in b:
        return None
    out: list[str] = []
    old_lines, new_lines = a.splitlines(keepends=True), b.splitlines(keepends=True)
    for i, line in enumerate(difflib.unified_diff(old_lines, new_lines, n=3)):
        if i < 2:
            continue  # file headers
        if line.endswith("\n"):
            out.append(line[:-1])
        else:
            out += [line, "\\ No newline at end of file"]
    return "\n".join(out)


def compare_snapshots(base: Snapshot, head: Snapshot) -> Comparison:
    files: list[ChangedFile] = []
    for path in sorted(base.files.keys() | head.files.keys()):
        old, new = base.files.get(path), head.files.get(path)
        if old == new:
            continue
        status = "added" if old is None else "removed" if new is None else "modified"
        patch = make_patch(old or b"", new or b"")
        lines = patch.split("\n") if patch else []
        files.append(
            ChangedFile(
                path=path,
                status=status,
                blob_sha=blob_sha(new if new is not None else old or b""),
                patch=patch,
                additions=sum(line.startswith("+") for line in lines),
                deletions=sum(line.startswith("-") for line in lines),
            )
        )
    return Comparison(files, truncated=False)


class LocalRevision:
    """RevisionSource over two snapshots; used by the evaluation and by engine tests."""

    def __init__(self, base: Snapshot, head: Snapshot) -> None:
        self._base, self._head = base, head
        self._blobs = {blob_sha(c): c for c in head.files.values()}

    def compare(self) -> Comparison:
        return compare_snapshots(self._base, self._head)

    def head_tree(self) -> Tree:
        return Tree(
            {p: TreeEntry(p, blob_sha(c), len(c)) for p, c in self._head.files.items()}, False
        )

    def read_blob(self, blob_sha: str, max_bytes: int) -> bytes:
        content = self._blobs[blob_sha]
        if len(content) > max_bytes:
            raise BlobTooLarge
        return content
