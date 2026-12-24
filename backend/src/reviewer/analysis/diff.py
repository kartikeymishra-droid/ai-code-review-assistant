"""Unified-diff parsing and mapping of findings to GitHub inline comment positions."""

import re
from dataclasses import dataclass

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Hunk:
    """Head-side view of one hunk."""

    lines: frozenset[int]  # every head line shown in the hunk (added + context)
    added: frozenset[int]
    # Head lines next to a pure deletion, so removing code still marks its function as changed.
    # Replaced lines need no anchor: their new version is in `added`.
    deletion_anchors: frozenset[int]
    # Deleted code as (head line it stood before, lines).
    removed: tuple[tuple[int, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class InlinePosition:
    line: int
    start_line: int | None  # set only for multi-line comments


class PatchError(ValueError):
    pass


def parse_patch(patch: str) -> list[Hunk]:
    hunks: list[Hunk] = []
    raw = patch.split("\n")
    i = 0
    while i < len(raw):
        header = _HUNK.match(raw[i])
        if not header:
            if raw[i] == "" and i == len(raw) - 1:
                break
            raise PatchError(f"unexpected content outside a hunk at patch line {i + 1}")
        old_left = int(header[2] or 1)
        new_left = int(header[4] or 1)
        # "+N,0" means the hunk sits after line N and shows no head lines.
        new_line = int(header[3]) + (1 if new_left == 0 else 0)
        lines: set[int] = set()
        added: set[int] = set()
        anchors: set[int] = set()
        pending: set[int] = set()
        removed: dict[int, list[str]] = {}
        i += 1
        # Counts, not prefixes, decide where a hunk ends: a deleted line can look like a header.
        while old_left > 0 or new_left > 0:
            if i >= len(raw):
                raise PatchError("hunk ended early")
            marker = raw[i][:1]
            if marker == "+":
                pending.clear()
                lines.add(new_line)
                added.add(new_line)
                new_line += 1
                new_left -= 1
            elif marker == "-":
                pending = {max(1, new_line - 1), new_line}
                removed.setdefault(new_line, []).append(raw[i][1:])
                old_left -= 1
            elif marker == "\\":
                pass
            elif marker in (" ", ""):
                anchors |= pending
                pending.clear()
                lines.add(new_line)
                new_line += 1
                old_left -= 1
                new_left -= 1
            else:
                raise PatchError(f"unknown diff marker {marker!r}")
            i += 1
        anchors |= pending
        while i < len(raw) and raw[i].startswith("\\"):
            i += 1
        blocks = tuple((n, tuple(text)) for n, text in removed.items())
        hunks.append(Hunk(frozenset(lines), frozenset(added), frozenset(anchors), blocks))
    return hunks


def added_lines(hunks: list[Hunk]) -> set[int]:
    return set().union(*(h.added for h in hunks)) if hunks else set()


def touched_lines(hunks: list[Hunk]) -> set[int]:
    return added_lines(hunks).union(*(h.deletion_anchors for h in hunks)) if hunks else set()


def inline_position(hunks: list[Hunk], start: int, end: int) -> InlinePosition | None:
    """Where GitHub will accept a RIGHT-side comment for [start, end], or None.

    Both ends of a multi-line comment must be in the same hunk. When only part of the
    range is visible we anchor to a single visible line instead of guessing a range.
    """
    for hunk in hunks:
        if start in hunk.lines and end in hunk.lines:
            return InlinePosition(end, start if start != end else None)
    for hunk in hunks:
        visible = sorted(n for n in hunk.added if start <= n <= end)
        if visible:
            return InlinePosition(visible[0], None)
    return None
