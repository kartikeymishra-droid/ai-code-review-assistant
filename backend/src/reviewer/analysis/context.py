"""Bounded retrieval around changed code. All lookups are by name and path, not by meaning."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from reviewer.analysis.diff import Hunk, added_lines, touched_lines
from reviewer.analysis.python_syntax import (
    Definition,
    ImportedName,
    ParsedFile,
    called_names,
    parse_python,
)
from reviewer.config import Settings

WINDOW = 12  # lines kept around a change that is outside any function or in a huge one


@dataclass(frozen=True)
class Excerpt:
    path: str
    kind: str  # changed_function | changed_region | imports | definition | reference | test
    symbol: str | None
    start_line: int
    lines: tuple[str, ...]

    @property
    def end_line(self) -> int:
        return self.start_line + len(self.lines) - 1

    @property
    def size(self) -> int:
        return sum(len(line) + 10 for line in self.lines) + 80


@dataclass
class FileUnit:
    """One changed file with everything the model will see about it."""

    path: str
    parsed: ParsedFile
    hunks: list[Hunk]
    added: set[int]
    changed: list[Excerpt] = field(default_factory=list)
    context: list[Excerpt] = field(default_factory=list)
    # Deleted code as (head line it stood before, lines). Shown, but findings cannot cite it.
    removed: list[tuple[int, tuple[str, ...]]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def removed_size(self) -> int:
        return sum(sum(len(line) + 10 for line in lines) + 80 for _, lines in self.removed)

    @property
    def size(self) -> int:
        return sum(e.size for e in [*self.changed, *self.context]) + self.removed_size

    def reviewable(self, start: int, end: int) -> bool:
        """The range must overlap a changed excerpt; retrieved context is not up for review."""
        return any(e.start_line <= end and start <= e.end_line for e in self.changed)


class FileReader:
    """Reads Python files at the head commit, with a hard cap on how many are fetched."""

    def __init__(self, paths: set[str], read: Callable[[str], str | None], limit: int) -> None:
        self.paths = paths
        self._read = read
        self._remaining = limit
        self._cache: dict[str, ParsedFile | None] = {}
        self.exhausted = False

    def parsed(self, path: str) -> ParsedFile | None:
        if path in self._cache:
            return self._cache[path]
        if path not in self.paths:
            return None
        if self._remaining <= 0:
            self.exhausted = True
            return None
        self._remaining -= 1
        source = self._read(path)
        self._cache[path] = parse_python(path, source) if source is not None else None
        return self._cache[path]


def _excerpt(
    parsed: ParsedFile, first: int, last: int, kind: str, symbol: str | None
) -> Excerpt | None:
    lines = parsed.lines
    first, last = max(1, first), min(last, len(lines))
    if first > last:
        return None
    return Excerpt(parsed.path, kind, symbol, first, tuple(lines[first - 1 : last]))


def _windows(lines: set[int], limit: int) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for n in sorted(lines):
        first, last = max(1, n - WINDOW), min(limit, n + WINDOW)
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first, last))
    return merged


def _module_regions(lines: set[int], parsed: ParsedFile) -> list[tuple[int, int]]:
    """Like _windows, but each region stops at the nearest function."""
    in_function = {n for f in parsed.functions for n in range(f.start_line, f.end_line + 1)}
    regions: dict[tuple[int, int], None] = {}
    for n in sorted(lines):
        if any(first <= n <= last for first, last in regions):
            continue
        first = last = n
        while first > max(1, n - WINDOW) and first - 1 not in in_function:
            first -= 1
        # Grow along with further changed lines so one block of edits stays one region.
        limit = n + WINDOW
        while last < min(limit, len(parsed.lines)) and last + 1 not in in_function:
            last += 1
            if last in lines:
                limit = last + WINDOW
        if regions and first <= (previous := next(reversed(regions)))[1]:
            first = previous[1] + 1
        regions[(first, last)] = None
    return list(regions)


def module_candidates(module: str, importer: str, paths: set[str]) -> list[str]:
    """Repository paths an import could refer to, judging only by its spelling."""
    dots = len(module) - len(module.lstrip("."))
    parts = [p for p in module.lstrip(".").split(".") if p]
    if dots:
        base = PurePosixPath(importer).parent
        for _ in range(dots - 1):
            base = base.parent
        roots = [base]
    else:
        # Try the repository root, "src/", then each parent of the importing file.
        roots = [PurePosixPath("."), PurePosixPath("src"), *PurePosixPath(importer).parents]
    found: dict[str, None] = {}
    for root in roots:
        target = root.joinpath(*parts) if parts else root
        for candidate in (f"{target}.py", f"{target}/__init__.py"):
            if candidate in paths:
                found.setdefault(candidate)
    return list(found)


def _resolve(
    callee: str, parsed: ParsedFile, reader: FileReader
) -> tuple[ParsedFile, Definition] | None:
    head, _, rest = callee.partition(".")
    if head in ("self", "cls") and rest and "." not in rest:
        for d in parsed.functions:
            if d.name == rest and "." in d.qualified_name:
                return parsed, d
        return None
    if not rest:
        for d in parsed.definitions:
            if d.qualified_name == head:
                return parsed, d
    imported: ImportedName | None = next((i for i in parsed.imports if i.local == head), None)
    if imported is None:
        return None
    # "from pkg import mod; mod.func()" imports a module, not a symbol.
    attempts: list[tuple[str, str]] = []
    if imported.name is not None:
        attempts.append((imported.module, imported.name))
        if rest:
            joiner = "" if imported.module.endswith(".") else "."
            attempts.append((f"{imported.module}{joiner}{imported.name}", rest))
    elif rest:
        dotted_module, _, leaf = callee.rpartition(".")
        attempts.append((dotted_module if "." in imported.module else imported.module, leaf))
    for module, symbol in attempts:
        for path in module_candidates(module, parsed.path, reader.paths):
            target = reader.parsed(path)
            if target is None:
                continue
            for d in target.definitions:
                if d.qualified_name == symbol:
                    return target, d
    return None


def _test_paths(path: str, paths: set[str]) -> list[str]:
    stem = PurePosixPath(path).stem
    names = {f"test_{stem}.py", f"{stem}_test.py"}
    return sorted(p for p in paths if PurePosixPath(p).name in names)[:2]


def build_unit(
    parsed: ParsedFile, hunks: list[Hunk], reader: FileReader, settings: Settings
) -> FileUnit:
    unit = FileUnit(parsed.path, parsed, hunks, added_lines(hunks))
    total = len(parsed.lines)
    touched = {n for n in touched_lines(hunks) if 1 <= n <= total}

    functions: dict[str, tuple[Definition, set[int]]] = {}
    loose: set[int] = set()
    for line in touched:
        fn = parsed.outermost_function(line)
        if fn is None:
            loose.add(line)
        else:
            functions.setdefault(f"{fn.qualified_name}:{fn.start_line}", (fn, set()))[1].add(line)

    changed: list[Excerpt | None] = []
    for fn, lines in sorted(functions.values(), key=lambda item: item[0].start_line):
        whole = _excerpt(parsed, fn.start_line, fn.end_line, "changed_function", fn.qualified_name)
        if whole is not None and whole.size <= settings.max_function_chars:
            changed.append(whole)
            continue
        unit.notes.append(f"{fn.qualified_name} is too long; only lines near changes were reviewed")
        for first, last in _windows(lines, total):
            changed.append(
                _excerpt(
                    parsed, max(first, fn.start_line), min(last, fn.end_line),
                    "changed_region", fn.qualified_name,
                )
            )  # fmt: skip
    # Import-only edits are visible in the imports excerpt and need no region of their own.
    # Blank lines between functions carry no meaning, and a region must not reach into a
    # function that did not change, or old code would be reviewed as if it were new.
    source = parsed.lines
    loose = {n for n in loose - parsed.import_lines if source[n - 1].strip()}
    for region in _module_regions(loose, parsed):
        changed.append(_excerpt(parsed, *region, "changed_region", None))
    unit.changed = [e for e in changed if e is not None]
    if parsed.has_syntax_errors:
        unit.notes.append("The parser found syntax it could not read; structure may be incomplete")

    _add_removed(unit, settings.max_context_chars_per_file // 2)
    _add_context(unit, reader, settings)
    return unit


def _add_removed(unit: FileUnit, budget: int) -> None:
    """Deleted code shares the context budget, so a large deletion cannot crowd out the review."""
    for hunk in unit.hunks:
        for before, lines in hunk.removed:
            budget -= 80
            kept: list[str] = []
            for line in lines:
                budget -= len(line) + 10
                if budget < 0:
                    break
                kept.append(line)
            if kept:
                unit.removed.append((before, tuple(kept)))
            if budget < 0:
                unit.notes.append("Some deleted code was left out by the context budget")
                return


def _add_context(unit: FileUnit, reader: FileReader, settings: Settings) -> None:
    parsed = unit.parsed
    budget = settings.max_context_chars_per_file - unit.removed_size
    taken: set[tuple[str, int]] = {(e.path, e.start_line) for e in unit.changed}
    dropped = 0

    def add(excerpt: Excerpt | None) -> None:
        nonlocal budget, dropped
        if excerpt is None or (excerpt.path, excerpt.start_line) in taken:
            return
        if excerpt.size > budget:
            dropped += 1
            return
        taken.add((excerpt.path, excerpt.start_line))
        budget -= excerpt.size
        unit.context.append(excerpt)

    if parsed.import_lines:
        # Imports are usually one block; function-level imports already show in their function.
        top = {n for n in parsed.import_lines if parsed.outermost_function(n) is None}
        if top:
            last = min(max(top), min(top) + 60)
            add(_excerpt(parsed, min(top), last, "imports", None))

    for excerpt in unit.changed:
        owner = parsed.enclosing_class(excerpt.start_line)
        if owner is not None:
            add(
                _excerpt(
                    parsed, owner.start_line, min(owner.start_line + 15, excerpt.start_line - 1),
                    "definition", owner.qualified_name,
                )
            )  # fmt: skip

    for excerpt in unit.changed:
        for callee in called_names(parsed, excerpt.start_line, excerpt.end_line):
            hit = _resolve(callee, parsed, reader)
            if hit is None:
                continue
            target, definition = hit
            if target.path == unit.path and unit.reviewable(
                definition.start_line, definition.end_line
            ):
                continue
            last = min(definition.end_line, definition.start_line + 80)
            add(_excerpt(target, definition.start_line, last, "reference",
                         definition.qualified_name))  # fmt: skip

    symbols = {e.symbol.rpartition(".")[2] for e in unit.changed if e.symbol}
    for path in _test_paths(unit.path, reader.paths):
        test_file = reader.parsed(path)
        if test_file is None:
            continue
        for fn in test_file.functions:
            body = "\n".join(test_file.lines[fn.start_line - 1 : fn.end_line])
            if any(symbol in body for symbol in symbols):
                add(_excerpt(test_file, fn.start_line, fn.end_line, "test", fn.qualified_name))

    if dropped:
        unit.notes.append(f"{dropped} context excerpt(s) left out by the context budget")
    if reader.exhausted:
        unit.notes.append("Related-file limit reached; some references were not looked up")
