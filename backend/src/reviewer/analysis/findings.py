"""Finding schema, validation, deduplication and ranking.

Model output is untrusted. A finding survives only if it names a reviewed file, points at
real lines in changed code, and quotes code that is actually there.
"""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from reviewer.analysis.context import FileUnit
from reviewer.models import Category, Severity

MAX_RANGE = 60
MAX_RAW_FINDINGS = 50

SEVERITY_ORDER = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3}


def _text(minimum: int, maximum: int) -> Any:
    return StringConstraints(strip_whitespace=True, min_length=minimum, max_length=maximum)


class FindingDraft(BaseModel):
    """Exactly what a model or a check must supply. There is no confidence field on purpose."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: Category
    severity: Severity
    file: Annotated[str, _text(1, 500)]
    start_line: int
    end_line: int
    title: Annotated[str, _text(8, 160)]
    explanation: Annotated[str, _text(20, 2000)]
    trigger: Annotated[str, _text(10, 1000)]
    consequence: Annotated[str, _text(10, 1000)]
    evidence: Annotated[str, StringConstraints(min_length=3, max_length=2000)]
    remediation: Annotated[str, _text(10, 2000)]


class ValidatedFinding(BaseModel):
    model_config = ConfigDict(frozen=True)
    draft: FindingDraft
    source: str
    rule: str | None = None
    symbol: str | None = None
    fingerprint: str


class InvalidModelOutput(Exception):
    """The response as a whole could not be used."""


def output_schema() -> dict[str, Any]:
    """JSON Schema for providers that can constrain output. Limits stay in our own validation."""
    text = {"type": "string"}
    properties: dict[str, Any] = {
        "category": {"type": "string", "enum": [c.value for c in Category]},
        "severity": {"type": "string", "enum": [s.value for s in Severity]},
        "file": text,
        "start_line": {"type": "integer"},
        "end_line": {"type": "integer"},
        "title": text,
        "explanation": text,
        "trigger": text,
        "consequence": text,
        "evidence": text,
        "remediation": text,
    }
    item = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"findings": {"type": "array", "items": item}},
        "required": ["findings"],
        "additionalProperties": False,
    }


def parse_model_output(raw: str) -> list[Any]:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InvalidModelOutput("response is not valid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise InvalidModelOutput("response has no findings list")
    if len(data["findings"]) > MAX_RAW_FINDINGS:
        raise InvalidModelOutput("response has too many findings")
    findings: list[Any] = data["findings"]
    return findings


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def fingerprint(path: str, category: str, symbol: str | None, evidence: str) -> str:
    """Stable across pushes that only move code, so old findings are not reported twice."""
    key = "\x1f".join([path, category, symbol or "", _squash(evidence)])
    return hashlib.sha256(key.encode()).hexdigest()


def validate(
    raw: Any, units: Mapping[str, FileUnit], source: str, rule: str | None = None
) -> ValidatedFinding | str:
    """Returns the finding, or the reason it was rejected."""
    if isinstance(raw, FindingDraft):
        draft = raw
    else:
        try:
            draft = FindingDraft.model_validate(raw)
        except ValidationError:
            return "schema"
    unit = units.get(draft.file)
    if unit is None:
        return "unknown_file"
    lines = unit.parsed.lines
    if not 1 <= draft.start_line <= draft.end_line <= len(lines):
        return "line_out_of_range"
    if draft.end_line - draft.start_line >= MAX_RANGE:
        return "range_too_wide"
    if not unit.reviewable(draft.start_line, draft.end_line):
        return "outside_changed_code"
    cited = _squash("\n".join(lines[draft.start_line - 1 : draft.end_line]))
    evidence = _squash(draft.evidence)
    if len(evidence) < 3 or evidence not in cited:
        return "evidence_mismatch"
    owner = unit.parsed.innermost_function(draft.start_line)
    symbol = owner.qualified_name if owner else None
    return ValidatedFinding(
        draft=draft,
        source=source,
        rule=rule,
        symbol=symbol,
        fingerprint=fingerprint(draft.file, draft.category, symbol, draft.evidence),
    )


def _duplicates(a: ValidatedFinding, b: ValidatedFinding) -> bool:
    if a.fingerprint == b.fingerprint:
        return True
    x, y = a.draft, b.draft
    if x.file != y.file or x.category != y.category:
        return False
    if a.source == b.source:
        # One source reporting two problems on overlapping lines may be two real problems.
        return (x.start_line, x.end_line, x.title) == (y.start_line, y.end_line, y.title)
    return x.start_line <= y.end_line and y.start_line <= x.end_line


def rank_and_deduplicate(
    findings: Iterable[ValidatedFinding], rejected: Counter[str]
) -> list[ValidatedFinding]:
    """Deterministic checks win ties, then severity, then security before correctness."""
    kept: list[ValidatedFinding] = []
    for finding in sorted(findings, key=lambda f: f.source != "check"):
        if any(_duplicates(finding, other) for other in kept):
            rejected["duplicate"] += 1
        else:
            kept.append(finding)
    return sorted(
        kept,
        key=lambda f: (
            SEVERITY_ORDER[f.draft.severity],
            f.draft.category != Category.SECURITY,
            f.draft.file,
            f.draft.start_line,
        ),
    )
