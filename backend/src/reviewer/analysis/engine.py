"""Runs one review: select files, retrieve context, check, ask the model, validate."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from reviewer.analysis.checks import run_checks
from reviewer.analysis.context import FileReader, FileUnit, build_unit
from reviewer.analysis.diff import PatchError, parse_patch
from reviewer.analysis.filters import looks_generated, skip_reason_for_path
from reviewer.analysis.findings import (
    InvalidModelOutput,
    ValidatedFinding,
    output_schema,
    parse_model_output,
    rank_and_deduplicate,
    validate,
)
from reviewer.analysis.project import ProjectContext, build_project_context
from reviewer.analysis.prompt import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt
from reviewer.analysis.python_syntax import parse_python
from reviewer.analysis.source import BlobTooLarge, ChangedFile, Comparison, RevisionSource
from reviewer.config import Settings
from reviewer.llm.base import LLMProvider, LLMRequest, LLMResponse
from reviewer.observability import get_logger

log = get_logger(__name__)


@dataclass
class FileCoverage:
    path: str
    status: str  # reviewed | partial | skipped
    reason: str | None = None
    changed_lines: int = 0
    functions: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class AnalysisResult:
    findings: list[ValidatedFinding]
    rejected: dict[str, int]
    coverage: dict[str, Any]
    units: dict[str, FileUnit]


@dataclass(frozen=True)
class CallRecord:
    batch: int
    response: LLMResponse
    outcome: str


class AnalysisUnusable(Exception):
    """No batch produced usable output, so an empty result would be misleading."""


def retrieval_config(settings: Settings) -> dict[str, Any]:
    keys = (
        "max_files", "max_file_bytes", "max_function_chars", "max_context_chars_per_file",
        "max_related_files", "max_project_context_chars", "max_batch_chars", "max_batches",
        "max_findings_per_run",
    )  # fmt: skip
    return {
        "strategy": "tree-sitter-names-v2",
        "effort": settings.llm_effort,
        **{k: getattr(settings, k) for k in keys},
    }


def _batches(units: list[FileUnit], settings: Settings) -> tuple[list[list[FileUnit]], list[str]]:
    """First-fit packing in diff order. Whatever does not fit is reported, not dropped quietly."""
    batches: list[list[FileUnit]] = []
    sizes: list[int] = []
    left_out: list[str] = []
    for unit in units:
        for i, size in enumerate(sizes):
            if size + unit.size <= settings.max_batch_chars:
                batches[i].append(unit)
                sizes[i] += unit.size
                break
        else:
            if len(batches) < settings.max_batches and unit.size <= settings.max_batch_chars:
                batches.append([unit])
                sizes.append(unit.size)
            else:
                left_out.append(unit.path)
    return batches, left_out


def analyze(
    source: RevisionSource,
    provider: LLMProvider,
    settings: Settings,
    *,
    title: str,
    description: str,
    on_call: Callable[[CallRecord], None] = lambda _record: None,
) -> AnalysisResult:
    comparison = source.compare()
    coverage: dict[str, FileCoverage] = {}
    units, project = _select_units(source, settings, comparison, coverage)

    rejected: Counter[str] = Counter()
    findings: list[ValidatedFinding] = []
    for unit in units.values():
        for result in run_checks(unit):
            outcome = validate(result.draft, units, "check", result.rule)
            if isinstance(outcome, str):
                rejected[outcome] += 1
            else:
                findings.append(outcome)

    batches, left_out = _batches([u for u in units.values() if u.changed], settings)
    for path in left_out:
        # Deterministic checks still ran on these files.
        coverage[path].status, coverage[path].reason = "partial", "context_budget"
    failed_batches = 0
    # The reviewer works alone: it is not told what the fixed checks found.
    for index, batch in enumerate(batches):
        raw_findings = _ask(
            provider, settings, title, description, project, index, batch, on_call
        )
        if raw_findings is None:
            failed_batches += 1
            for unit in batch:
                coverage[unit.path].status = "partial"
                coverage[unit.path].reason = "model_output_invalid"
            continue
        # A batch may only make claims about the files it was shown.
        visible = {u.path: u for u in batch}
        for raw in raw_findings:
            outcome = validate(raw, visible, "model")
            if isinstance(outcome, str):
                rejected[outcome] += 1
            else:
                findings.append(outcome)
    if batches and failed_batches == len(batches):
        raise AnalysisUnusable("the model returned no usable output")

    files = [c.as_json() for c in coverage.values()]
    return AnalysisResult(
        findings=rank_and_deduplicate(findings, rejected),
        rejected=dict(rejected),
        coverage={
            "files": files,
            "counts": dict(Counter(f["status"] for f in files)),
            "file_list_truncated": comparison.truncated,
            "model_batches": len(batches),
            "project_context": [path for path, _ in project.documents] if batches else [],
        },
        units=units,
    )


def _select_units(
    source: RevisionSource,
    settings: Settings,
    comparison: Comparison,
    coverage: dict[str, FileCoverage],
) -> tuple[dict[str, FileUnit], ProjectContext]:
    units: dict[str, FileUnit] = {}
    selected: list[ChangedFile] = []
    for f in comparison.files:
        item = coverage[f.path] = FileCoverage(f.path, "skipped", changed_lines=f.additions)
        item.reason = skip_reason_for_path(f.path, f.status)
        if item.reason is None and f.blob_sha is None:
            item.reason = "no_patch"
        if item.reason is None and f.patch is None:
            # GitHub omits patches for very large diffs, and for renames without edits.
            item.reason = "no_patch" if f.additions or f.deletions else "no_content_change"
        if item.reason is None and len(selected) >= settings.max_files:
            item.reason = "file_limit"
        if item.reason is None:
            selected.append(f)
    if not selected:
        return units, ProjectContext()

    tree = source.head_tree()

    def read(path: str) -> str | None:
        entry = tree.entries.get(path)
        if entry is None or entry.size > settings.max_file_bytes:
            return None
        try:
            return source.read_blob(entry.blob_sha, settings.max_file_bytes).decode("utf-8")
        except (UnicodeDecodeError, BlobTooLarge):
            return None

    python_paths = {p for p in tree.entries if p.endswith(".py")}
    reader = FileReader(python_paths, read, settings.max_related_files)

    for f in selected:
        item = coverage[f.path]
        assert f.blob_sha is not None and f.patch is not None  # noqa: S101 - checked above
        entry = tree.entries.get(f.path)
        if entry is not None and entry.size > settings.max_file_bytes:
            item.reason = "too_large"
            continue
        try:
            text = source.read_blob(f.blob_sha, settings.max_file_bytes).decode("utf-8")
            hunks = parse_patch(f.patch)
        except BlobTooLarge:
            item.reason = "too_large"
            continue
        except UnicodeDecodeError:
            item.reason = "not_utf8"
            continue
        except PatchError:
            item.reason = "invalid_patch"
            continue
        if looks_generated(text):
            item.reason = "generated"
            continue
        if not text.strip():
            item.reason = "no_content_change"
            continue
        unit = units[f.path] = build_unit(parse_python(f.path, text), hunks, reader, settings)
        item.status, item.reason = "reviewed", None
        item.functions = sorted({e.symbol for e in unit.changed if e.symbol})
        item.context = [f"{e.kind}: {e.path}:{e.start_line}-{e.end_line}" for e in unit.context]
        item.notes = list(unit.notes)
        if tree.truncated:
            item.notes.append("Repository listing was truncated; some references may be missing")
        if any("too long" in n for n in unit.notes):
            item.status = "partial"
    # With a cut-off file list we cannot tell which project files the author changed.
    if comparison.truncated or not any(u.changed for u in units.values()):
        return units, ProjectContext()
    changed = {f.path for f in comparison.files}
    budget = settings.max_project_context_chars
    return units, build_project_context(set(tree.entries), changed, read, budget)


def _ask(
    provider: LLMProvider,
    settings: Settings,
    title: str,
    description: str,
    project: ProjectContext,
    index: int,
    batch: list[FileUnit],
    on_call: Callable[[CallRecord], None],
) -> list[Any] | None:
    for _ in range(settings.llm_invalid_output_retries + 1):
        request = LLMRequest(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(title, description, batch, project),
            schema=output_schema(),
            max_output_tokens=settings.llm_max_output_tokens,
        )
        response = provider.complete(request)
        try:
            if response.stop_reason != "end_turn":
                raise InvalidModelOutput(f"stopped early: {response.stop_reason}")
            parsed = parse_model_output(response.text)
        except InvalidModelOutput as exc:
            on_call(CallRecord(index, response, "invalid_output"))
            log.warning("model_output_invalid", batch=index, reason=str(exc))
            if response.stop_reason == "refusal":
                return None  # the same request would be refused again
            continue
        on_call(CallRecord(index, response, "ok"))
        return parsed
    return None


__all__ = ["PROMPT_VERSION", "AnalysisResult", "AnalysisUnusable", "analyze", "retrieval_config"]
