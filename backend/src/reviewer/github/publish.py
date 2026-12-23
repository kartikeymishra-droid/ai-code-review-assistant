"""Turning findings into one GitHub review, and recognising it again later."""

import re
import uuid
from collections.abc import Iterable

from reviewer.github.client import InlineComment, RemoteComment, RemoteReview
from reviewer.models import Finding, FindingPlacement, ReviewRun

_ZWSP = "\u200b"
_FINDING_MARKER = re.compile(r"<!-- ai-review finding=([0-9a-f]{64}) -->")
BODY_LIMIT = 60_000  # GitHub's limit is 65,536 characters


def run_marker(run_id: uuid.UUID) -> str:
    return f"<!-- ai-review run={run_id} -->"


def finding_marker(fingerprint: str) -> str:
    return f"<!-- ai-review finding={fingerprint} -->"


def inert(text: str) -> str:
    """Model text is influenced by untrusted code. Keep it readable, but unable to notify
    people, link anywhere, embed HTML or images, or offer a one-click suggested change."""
    text = text.replace("```", f"`{_ZWSP}`{_ZWSP}`")
    text = text.replace("@", f"@{_ZWSP}").replace("<", f"<{_ZWSP}")
    text = text.replace("](", f"]{_ZWSP}(").replace("]:", f"]{_ZWSP}:")
    text = text.replace("://", f":{_ZWSP}//").replace("www.", f"www{_ZWSP}.")
    return re.sub(r"(#|GH-)(?=\d)", rf"\1{_ZWSP}", text)


def _fenced(code: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}python\n{code}\n{fence}"


def _location(f: Finding) -> str:
    path = f.path.replace("`", "'").replace("\n", " ")
    lines = f"{f.start_line}" if f.start_line == f.end_line else f"{f.start_line}-{f.end_line}"
    return f"`{path}:{lines}`"


def _details(f: Finding) -> str:
    return (
        f"**{f.severity.value.capitalize()} {f.category.value}: {inert(f.title)}**\n\n"
        f"{inert(f.explanation)}\n\n"
        f"**When it happens:** {inert(f.trigger)}\n\n"
        f"**Result:** {inert(f.consequence)}\n\n"
        f"**Suggested fix:** {inert(f.remediation)}"
    )


def inline_comments(findings: Iterable[Finding]) -> list[InlineComment]:
    return [
        InlineComment(
            path=f.path,
            line=f.comment_line,
            start_line=f.comment_start_line,
            body=f"{_details(f)}\n\n{finding_marker(f.fingerprint)}",
        )
        for f in findings
        if f.placement == FindingPlacement.INLINE and f.comment_line is not None
    ]


def review_body(run: ReviewRun, findings: list[Finding]) -> str:
    inline = sum(f.placement == FindingPlacement.INLINE for f in findings)
    summary = [f for f in findings if f.placement == FindingPlacement.SUMMARY]
    total = inline + len(summary)
    parts = [
        f"Found {total} possible {'issue' if total == 1 else 'issues'} in `{run.head_sha[:7]}`."
    ]
    if run.provider == "mock":
        parts.insert(0, "**Demo output.** Written by a rule-based mock, not an AI model.")
    if summary:
        parts.append("These could not be attached to a line in the diff:")
        parts += [
            f"{_location(f)}\n\n{_details(f)}\n\n{_fenced(f.evidence)}\n\n"
            f"{finding_marker(f.fingerprint)}"
            for f in summary
        ]
    counts = (run.coverage or {}).get("counts", {})
    parts.append(
        f"Files reviewed: {counts.get('reviewed', 0)}, partly reviewed: "
        f"{counts.get('partial', 0)}, skipped: {counts.get('skipped', 0)}. "
        "Automated review can be wrong; check each point before acting on it."
    )
    marker = run_marker(run.id)
    body = "\n\n".join(parts)
    if len(body) > BODY_LIMIT:
        body = body[:BODY_LIMIT] + "\n\n[Cut here. The dashboard has the full list.]"
    return f"{body}\n\n{marker}"


def find_our_review(
    reviews: Iterable[RemoteReview], run_id: uuid.UUID, app_slug: str
) -> RemoteReview | None:
    """Anyone can copy a marker into a review, so the author must be our App's bot user."""
    marker = run_marker(run_id)
    for review in reviews:
        if (
            marker in review.body
            and review.author_type == "Bot"
            and review.author == f"{app_slug}[bot]"
        ):
            return review
    return None


def comment_ids(comments: Iterable[RemoteComment]) -> dict[str, int]:
    found: dict[str, int] = {}
    for comment in comments:
        if match := _FINDING_MARKER.search(comment.body):
            found[match[1]] = comment.id
    return found
