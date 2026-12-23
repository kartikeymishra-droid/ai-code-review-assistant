"""Deterministic checks. Few on purpose: each must be right nearly every time it fires.

They see syntax only, so they match names as written (a renamed import of `subprocess`
would be missed). They report only when a changed line is part of the match.
"""

import textwrap
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from tree_sitter import Node

from reviewer.analysis.context import FileUnit
from reviewer.analysis.findings import MAX_RANGE, FindingDraft
from reviewer.analysis.python_syntax import end_line, node_text, start_line, walk
from reviewer.models import Category, Severity


@dataclass(frozen=True)
class CheckResult:
    rule: str
    draft: FindingDraft


@dataclass(frozen=True)
class _Text:
    severity: Severity
    category: Category
    title: str
    explanation: str
    trigger: str
    consequence: str
    remediation: str


_Hit = tuple[Node, _Text]


def _arguments(call: Node) -> tuple[list[Node], dict[str, Node]]:
    positional: list[Node] = []
    keywords: dict[str, Node] = {}
    args = call.child_by_field_name("arguments")
    for child in args.named_children if args else []:
        if child.type == "keyword_argument":
            value = child.child_by_field_name("value")
            if value is not None:
                keywords[node_text(child.child_by_field_name("name"))] = value
        elif child.type != "comment":
            positional.append(child)
    return positional, keywords


def _is_interpolated(node: Node) -> bool:
    """A string built from other values: f-string, %, + or .format()."""
    if node.type == "string":
        return any(c.type == "interpolation" for c in node.named_children)
    if node.type in ("concatenated_string", "parenthesized_expression"):
        return any(_is_interpolated(c) for c in node.named_children)
    if node.type == "binary_operator":
        sides = [node.child_by_field_name("left"), node.child_by_field_name("right")]
        has_string = any(s is not None and _contains_string(s) for s in sides)
        all_literal = all(s is not None and _is_literal(s) for s in sides)
        return has_string and not all_literal
    if node.type == "call":
        fn = node.child_by_field_name("function")
        if fn is not None and fn.type == "attribute":
            target = fn.child_by_field_name("object")
            is_format = node_text(fn.child_by_field_name("attribute")) == "format"
            return is_format and target is not None and _contains_string(target)
    return False


def _contains_string(node: Node) -> bool:
    if node.type in ("string", "concatenated_string"):
        return True
    return node.type in ("binary_operator", "parenthesized_expression") and any(
        _contains_string(c) for c in node.named_children
    )


def _is_literal(node: Node) -> bool:
    if node.type == "string":
        return not _is_interpolated(node)
    if node.type in ("binary_operator", "concatenated_string", "parenthesized_expression"):
        return all(_is_literal(c) for c in node.named_children)
    return node.type in ("integer", "float", "true", "false", "none")


def _calls(root: Node) -> Iterator[tuple[Node, str]]:
    for node in walk(root):
        if node.type == "call":
            yield node, node_text(node.child_by_field_name("function"))


def _sql_injection(unit: FileUnit) -> Iterator[_Hit]:
    for call, name in _calls(unit.parsed.root):
        if name.rpartition(".")[2] not in ("execute", "executemany", "executescript"):
            continue
        if "." not in name:
            continue
        positional, _ = _arguments(call)
        if positional and _is_interpolated(positional[0]):
            yield call, _Text(
                Severity.CRITICAL, Category.SECURITY,
                "SQL statement is built from interpolated values",
                "The query text is assembled with string interpolation before it reaches the "
                "database driver, so values are parsed as SQL instead of being bound as data.",
                "A value containing a quote or SQL keywords, such as `' OR '1'='1`, reaches one "
                "of the interpolated expressions.",
                "The attacker can change the query: read or modify other rows, or run extra "
                "statements if the driver allows them.",
                "Pass values as bound parameters, e.g. `execute(\"... WHERE id = %s\", (value,))`. "
                "If an identifier must vary, choose it from a fixed allowlist.",
            )  # fmt: skip


def _shell_injection(unit: FileUnit) -> Iterator[_Hit]:
    for call, name in _calls(unit.parsed.root):
        positional, keywords = _arguments(call)
        command = positional[0] if positional else keywords.get("args")
        if command is None or not _is_interpolated(command):
            continue
        shell = keywords.get("shell")
        through_shell = name in ("os.system", "os.popen") or (
            name.startswith("subprocess.") and shell is not None and shell.type == "true"
        )
        if through_shell:
            yield call, _Text(
                Severity.CRITICAL, Category.SECURITY,
                "Shell command is built from interpolated values",
                "The command string is interpolated and then run by a shell, which interprets "
                "metacharacters in the interpolated values.",
                "An interpolated value contains shell syntax such as `; rm -rf ~` or `$(...)`.",
                "Arbitrary commands run with the privileges of this process.",
                "Pass an argument list without `shell=True`, e.g. "
                "`subprocess.run([\"tool\", value], check=True)`.",
            )  # fmt: skip


def _dynamic_eval(unit: FileUnit) -> Iterator[_Hit]:
    for call, name in _calls(unit.parsed.root):
        positional, _ = _arguments(call)
        if name in ("eval", "exec") and positional and not _is_literal(positional[0]):
            yield call, _Text(
                Severity.HIGH, Category.SECURITY,
                f"`{name}` runs a value that is not a constant",
                f"`{name}` compiles and runs whatever text it receives, and this argument is "
                "computed at run time.",
                "Any caller or stored input that influences the argument supplies Python code.",
                "Arbitrary code runs in this process, with access to its secrets and data.",
                "Parse data with `json.loads` or `ast.literal_eval`, or map allowed names to "
                "functions in a dictionary.",
            )  # fmt: skip


def _unsafe_yaml(unit: FileUnit) -> Iterator[_Hit]:
    for call, name in _calls(unit.parsed.root):
        if name != "yaml.load":
            continue
        positional, keywords = _arguments(call)
        loader = keywords.get("Loader") or (positional[1] if len(positional) > 1 else None)
        loader_name = node_text(loader).rpartition(".")[2]
        if loader_name in ("UnsafeLoader", "Loader", "CUnsafeLoader", "CLoader"):
            yield call, _Text(
                Severity.HIGH, Category.SECURITY,
                "YAML is loaded with a loader that can run code",
                f"`{loader_name}` constructs arbitrary Python objects from tags in the document.",
                "The document contains a tag such as `!!python/object/apply:os.system`.",
                "Loading the document runs attacker-chosen code.",
                "Use `yaml.safe_load(...)` or `Loader=yaml.SafeLoader`.",
            )  # fmt: skip


def _tls_disabled(unit: FileUnit) -> Iterator[_Hit]:
    for call, name in _calls(unit.parsed.root):
        if name.partition(".")[0] not in ("requests", "httpx", "session", "client"):
            continue
        _, keywords = _arguments(call)
        verify = keywords.get("verify")
        if verify is not None and verify.type == "false":
            yield call, _Text(
                Severity.HIGH, Category.SECURITY,
                "TLS certificate verification is turned off",
                "With `verify=False` the client accepts any certificate, so it cannot tell the "
                "real server from an impostor.",
                "Someone on the network path answers the connection with their own certificate.",
                "They can read and change the traffic, including credentials sent in it.",
                "Remove `verify=False`. For a private CA, pass its bundle: `verify=\"ca.pem\"`.",
            )  # fmt: skip


_MUTATORS = {"append", "extend", "add", "update", "insert", "setdefault", "pop", "clear", "remove"}


def _mutable_default(unit: FileUnit) -> Iterator[_Hit]:
    for node in walk(unit.parsed.root):
        if node.type != "function_definition":
            continue
        params, body = node.child_by_field_name("parameters"), node.child_by_field_name("body")
        if params is None or body is None:
            continue
        for param in params.named_children:
            if param.type not in ("default_parameter", "typed_default_parameter"):
                continue
            value = param.child_by_field_name("value")
            if value is None or not (
                value.type in ("list", "dictionary", "set")
                or node_text(value) in ("list()", "dict()", "set()")
            ):
                continue
            name = node_text(param.child_by_field_name("name"))
            # Harmless unless the shared object is changed, so require a visible mutation.
            if _is_mutated(body, name):
                yield param, _Text(
                    Severity.MEDIUM, Category.CORRECTNESS,
                    f"Default value of `{name}` is shared between calls and modified",
                    "Python evaluates defaults once, when the function is defined. This function "
                    f"changes `{name}` in place, so the change is still there on the next call.",
                    f"The function is called more than once without passing `{name}`.",
                    "Later calls start with data left over from earlier ones, which can mix up "
                    "results or leak data between requests.",
                    f"Use `{name}=None` and create a new object inside the function.",
                )  # fmt: skip


def _is_mutated(body: Node, name: str) -> bool:
    for node in walk(body):
        if node.type in ("assignment", "augmented_assignment"):
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier" and node_text(left) == name:
                # Rebound before (or instead of) mutation: stay quiet instead of guessing.
                return node.type == "augmented_assignment"
            if left is not None and left.type == "subscript":
                if node_text(left.child_by_field_name("value")) == name:
                    return True
        if node.type == "call":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "attribute":
                target = node_text(fn.child_by_field_name("object"))
                if target == name and node_text(fn.child_by_field_name("attribute")) in _MUTATORS:
                    return True
    return False


def _assert_tuple(unit: FileUnit) -> Iterator[_Hit]:
    for node in walk(unit.parsed.root):
        if node.type == "assert_statement" and node.named_children:
            condition = node.named_children[0]
            if condition.type == "tuple" and condition.named_children:
                yield node, _Text(
                    Severity.HIGH, Category.CORRECTNESS,
                    "Assertion on a tuple can never fail",
                    "The parentheses make the condition a non-empty tuple, which is always true.",
                    "The first element is false, which is the case the assertion exists for.",
                    "The bad state passes unnoticed and the code continues with it.",
                    "Remove the parentheses: `assert condition, \"message\"`.",
                )  # fmt: skip


def _is_literal_comparison(unit: FileUnit) -> Iterator[_Hit]:
    for node in walk(unit.parsed.root):
        if node.type != "comparison_operator":
            continue
        operators = {c.type for c in node.children if not c.is_named}
        operands = node.named_children
        if operators & {"is", "is not"} and any(
            c.type in ("string", "integer", "float") for c in operands
        ):
            yield node, _Text(
                Severity.MEDIUM, Category.CORRECTNESS,
                "`is` compares identity, not value, against a literal",
                "Whether two equal strings or numbers are the same object depends on interpreter "
                "caching, so the result is not defined by the language.",
                "The other operand is computed at run time, for example read from input or a file.",
                "The comparison is false for equal values and the wrong branch runs.",
                "Use `==` or `!=`.",
            )  # fmt: skip


def _missing_await(unit: FileUnit) -> Iterator[_Hit]:
    async_names = {f.qualified_name for f in unit.parsed.functions if f.is_async}
    sync_names = {f.name for f in unit.parsed.functions if not f.is_async}
    for node in walk(unit.parsed.root):
        # Only a bare statement: the coroutine is certainly dropped.
        if node.type != "call" or node.parent is None or node.parent.type != "expression_statement":
            continue
        name = node_text(node.child_by_field_name("function"))
        if name.startswith("self.") and name.count(".") == 1:
            owner = unit.parsed.enclosing_class(start_line(node))
            target = f"{owner.qualified_name}.{name[5:]}" if owner else ""
        else:
            target = name if name not in sync_names else ""
        if target in async_names:
            yield node, _Text(
                Severity.HIGH, Category.CORRECTNESS,
                f"Coroutine `{name}` is created but never awaited",
                f"`{name}` is defined with `async def` in this file. Calling it only creates a "
                "coroutine object; the body does not run until it is awaited.",
                "This statement executes.",
                "The work silently does not happen; Python only emits a RuntimeWarning.",
                f"Write `await {name}(...)`, or schedule it with `asyncio.create_task` and keep "
                "a reference.",
            )  # fmt: skip


_CHECKS: dict[str, Callable[[FileUnit], Iterator[_Hit]]] = {
    "sql-injection": _sql_injection,
    "shell-injection": _shell_injection,
    "dynamic-eval": _dynamic_eval,
    "unsafe-yaml": _unsafe_yaml,
    "tls-verification-disabled": _tls_disabled,
    "mutable-default": _mutable_default,
    "assert-tuple": _assert_tuple,
    "is-literal": _is_literal_comparison,
    "missing-await": _missing_await,
}


def run_checks(unit: FileUnit) -> list[CheckResult]:
    lines = unit.parsed.lines
    results: list[CheckResult] = []
    for rule, check in _CHECKS.items():
        for node, text in check(unit):
            first = start_line(node)
            last = min(end_line(node), first + MAX_RANGE - 1)
            if not unit.added.intersection(range(first, last + 1)):
                continue
            evidence = textwrap.dedent("\n".join(lines[first - 1 : last])).rstrip()[:2000]
            draft = FindingDraft(
                category=text.category,
                severity=text.severity,
                file=unit.path,
                start_line=first,
                end_line=last,
                title=text.title[:160],
                explanation=text.explanation,
                trigger=text.trigger,
                consequence=text.consequence,
                evidence=evidence,
                remediation=text.remediation,
            )
            results.append(CheckResult(rule, draft))
    return results
