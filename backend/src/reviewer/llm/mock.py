"""A deterministic stand-in for a hosted model.

It reads the same prompt text a real model would get and answers with the same JSON, so
parsing, validation, deduplication and publishing all run unchanged. Its "judgement" is a
handful of regular expressions. It says nothing about how well a real model reviews code.

It looks at context excerpts too, on purpose: findings there must be rejected downstream.
"""

import json
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from reviewer.llm.base import LLMRequest, LLMResponse

_CODE_LINE = re.compile(r"^\s*(\d+) ([+ ]) \| (.*)$")


@dataclass
class _Block:
    path: str
    lines: list[tuple[int, str]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(code for _, code in self.lines)


@dataclass(frozen=True)
class _Rule:
    pattern: re.Pattern[str]
    unless: re.Pattern[str] | None
    answer: dict[str, str]


_RULES = [
    _Rule(
        re.compile(r"range\(\s*len\(([\w.]+)\)\s*\+\s*1\s*\)"),
        None,
        {
            "category": "correctness", "severity": "high",
            "title": "Loop runs one step past the end of the sequence",
            "explanation": "`range(len(x) + 1)` also yields `len(x)`, which is not a valid index.",
            "trigger": "Any call: the last iteration uses an index equal to the length.",
            "consequence": "The last iteration raises IndexError, so the function never finishes.",
            "remediation": "Use `range(len(x))`, or iterate over the sequence directly.",
        },
    ),
    _Rule(
        re.compile(r"/\s*len\((?P<name>[\w.]+)\)"),
        re.compile(r"if (not )?(len\()?{name}\b|or 1\)"),
        {
            "category": "correctness", "severity": "medium",
            "title": "Average divides by zero when the collection is empty",
            "explanation": "The divisor is the length of a collection that nothing here checks.",
            "trigger": "The function is called with an empty collection.",
            "consequence": "ZeroDivisionError reaches the caller instead of a result.",
            "remediation": "Handle the empty case first and return a defined value or raise a "
            "clear error.",
        },
    ),
    _Rule(
        re.compile(r"(hexdigest\(\)|\bexpected\w*)\s*==|==\s*(\w*signature\b|\w+\.hexdigest\(\))"),
        None,
        {
            "category": "security", "severity": "high",
            "title": "Signature is compared with `==`, which leaks timing",
            "explanation": "String equality returns at the first difference, so response time "
            "depends on how much of the signature is right.",
            "trigger": "An attacker sends many guesses and measures the response time.",
            "consequence": "A valid signature can be recovered piece by piece and requests forged.",
            "remediation": "Compare with `hmac.compare_digest(expected, provided)`.",
        },
    ),
    _Rule(
        re.compile(r"open\(\s*(os\.path\.join\(|\w+\s*/\s*\w+)"),
        re.compile(r"resolve\(|basename\(|is_relative_to|commonpath|secure_filename"),
        {
            "category": "security", "severity": "high",
            "title": "File path from the caller can escape the base directory",
            "explanation": "The name is joined to the base directory without checking the result. "
            "`..` segments or an absolute path leave that directory.",
            "trigger": "The name is `../../etc/passwd` or an absolute path.",
            "consequence": "Files outside the intended directory can be read or overwritten.",
            "remediation": "Resolve the joined path and check `path.is_relative_to(base)` before "
            "opening it.",
        },
    ),
    _Rule(
        re.compile(r"\bpickle\.loads?\("),
        None,
        {
            "category": "security", "severity": "high",
            "title": "Unpickling data can run code chosen by whoever wrote it",
            "explanation": "The pickle format can call arbitrary functions while loading.",
            "trigger": "Someone who can write to the data source stores a crafted pickle.",
            "consequence": "Their code runs in this process when the data is loaded.",
            "remediation": "Store the data as JSON, or verify an HMAC over it before loading.",
        },
    ),
]  # fmt: skip


def _blocks(prompt: str) -> Iterator[_Block]:
    owner = ""
    context_path: str | None = None
    block: _Block | None = None
    for line in prompt.split("\n"):
        code = _CODE_LINE.match(line)
        if code and block is not None:
            block.lines.append((int(code[1]), code[3]))
        elif line.startswith("FILE "):
            owner, context_path = line[5:], None
        elif line.startswith("CONTEXT FROM "):
            context_path = line[13:]
        elif line.startswith("EXCERPT "):
            if block is not None:
                yield block
            block = _Block(context_path or owner)
            context_path = None
    if block is not None:
        yield block


class MockProvider:
    name = "mock"
    model = "mock-heuristics-1"

    def complete(self, request: LLMRequest) -> LLMResponse:
        started = time.monotonic()
        findings: list[dict[str, Any]] = []
        for block in _blocks(request.user):
            for rule in _RULES:
                for number, code in block.lines:
                    match = rule.pattern.search(code)
                    if not match or code.lstrip().startswith("#"):
                        continue
                    if rule.unless is not None:
                        name = re.escape(match.groupdict().get("name") or "")
                        if re.search(rule.unless.pattern.replace("{name}", name), block.text):
                            continue
                    findings.append(
                        {
                            "file": block.path, "start_line": number, "end_line": number,
                            "evidence": code.strip(), **rule.answer,
                        }
                    )  # fmt: skip
        text = json.dumps({"findings": findings})
        return LLMResponse(
            text=text,
            stop_reason="end_turn",
            model=self.model,
            # Rough size-based numbers so token budgets can be exercised. Not real usage.
            input_tokens=(len(request.system) + len(request.user)) // 4,
            output_tokens=len(text) // 4,
            estimated_cost_usd=None,
            latency_ms=int((time.monotonic() - started) * 1000),
        )
