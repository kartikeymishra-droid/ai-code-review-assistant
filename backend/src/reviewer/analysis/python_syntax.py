"""Syntax-only facts about a Python file, from Tree-sitter.

Nothing here resolves types, follows aliases at runtime, or evaluates code. Names are
matched as written. Callers must label anything derived from this as syntactic.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

import tree_sitter_python
from tree_sitter import Language, Node, Parser

_LANGUAGE = Language(tree_sitter_python.language())


@dataclass(frozen=True)
class Definition:
    kind: str  # "function" | "class"
    name: str
    qualified_name: str
    start_line: int  # includes decorators
    end_line: int
    is_async: bool = False


@dataclass(frozen=True)
class ImportedName:
    local: str
    module: str  # may start with dots for relative imports
    name: str | None  # None for "import module"


@dataclass
class ParsedFile:
    path: str
    source: str
    root: Node
    definitions: list[Definition] = field(default_factory=list)
    imports: list[ImportedName] = field(default_factory=list)
    import_lines: set[int] = field(default_factory=set)
    has_syntax_errors: bool = False

    @property
    def lines(self) -> list[str]:
        # split("\n") keeps numbering identical to git, unlike splitlines().
        lines = self.source.split("\n")
        return lines[:-1] if lines and lines[-1] == "" else lines

    @property
    def functions(self) -> list[Definition]:
        return [d for d in self.definitions if d.kind == "function"]

    def innermost_function(self, line: int) -> Definition | None:
        hits = [f for f in self.functions if f.start_line <= line <= f.end_line]
        return max(hits, key=lambda f: f.start_line, default=None)

    def outermost_function(self, line: int) -> Definition | None:
        hits = [f for f in self.functions if f.start_line <= line <= f.end_line]
        return min(hits, key=lambda f: f.start_line, default=None)

    def enclosing_class(self, line: int) -> Definition | None:
        hits = [
            d for d in self.definitions if d.kind == "class" and d.start_line <= line <= d.end_line
        ]
        return max(hits, key=lambda d: d.start_line, default=None)


def node_text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def start_line(node: Node) -> int:
    return node.start_point[0] + 1


def end_line(node: Node) -> int:
    row, column = node.end_point
    return row + 1 if column > 0 else max(row, node.start_point[0] + 1)


def walk(node: Node) -> Iterator[Node]:
    """Pre-order traversal without recursion, so deep nesting cannot blow the stack."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def parse_python(path: str, source: str) -> ParsedFile:
    tree = Parser(_LANGUAGE).parse(source.encode("utf-8"))
    parsed = ParsedFile(path, source, tree.root_node, has_syntax_errors=tree.root_node.has_error)
    stack: list[tuple[Node, str]] = [(tree.root_node, "")]
    while stack:
        node, scope = stack.pop()
        child_scope = scope
        if node.type in ("function_definition", "class_definition"):
            name = node_text(node.child_by_field_name("name"))
            child_scope = f"{scope}.{name}" if scope else name
            outer = node
            if node.parent is not None and node.parent.type == "decorated_definition":
                outer = node.parent
            is_function = node.type == "function_definition"
            parsed.definitions.append(
                Definition(
                    kind="function" if is_function else "class",
                    name=name,
                    qualified_name=child_scope,
                    start_line=start_line(outer),
                    end_line=end_line(node),
                    is_async=is_function and any(c.type == "async" for c in node.children),
                )
            )
        elif node.type in ("import_statement", "import_from_statement"):
            parsed.imports.extend(_imports(node))
            parsed.import_lines.update(range(start_line(node), end_line(node) + 1))
        stack.extend((child, child_scope) for child in reversed(node.children))
    parsed.definitions.sort(key=lambda d: d.start_line)
    return parsed


def _imports(node: Node) -> Iterator[ImportedName]:
    module_node = node.child_by_field_name("module_name")
    module = node_text(module_node) if node.type == "import_from_statement" else None
    for item in node.children_by_field_name("name"):
        if item.type == "aliased_import":
            name = node_text(item.child_by_field_name("name"))
            local = node_text(item.child_by_field_name("alias"))
        else:
            name = node_text(item)
            local = name if module is not None else name.split(".")[0]
        if module is None:
            yield ImportedName(local=local, module=name, name=None)
        else:
            yield ImportedName(local=local, module=module, name=name)


def called_names(parsed: ParsedFile, first: int, last: int) -> list[str]:
    """Dotted callee names as written inside a line range, in order, without duplicates."""
    seen: dict[str, None] = {}
    for node in walk(parsed.root):
        if node.type == "call" and first <= start_line(node) <= last:
            callee = node_text(node.child_by_field_name("function"))
            if callee and len(callee) <= 120 and "\n" not in callee and "(" not in callee:
                seen.setdefault(callee)
    return list(seen)
