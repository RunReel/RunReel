"""Format 2's tables of what a run's code is: its functions, and its files' try statements
(SPEC.md §5b.3). The recorder fills them as code first runs."""

from __future__ import annotations

import ast
import dis
import inspect
import sys
from collections.abc import Iterator
from types import CodeType
from typing import Any

from runreel.trace.model import FnFlag

_COMPREHENSIONS = ("<listcomp>", "<setcomp>", "<dictcomp>", "<genexpr>")


class Fns:
    """The fns table: a row per function that ran, [file, qualname, line, params, flags], in
    the order they first ran. Rows are found by id(code), and the code objects are kept, so an
    id is never reused while the run is recorded."""

    def __init__(self, module: CodeType, file: int = 0) -> None:
        self.rows: list[list[Any]] = []
        self.file = file
        self._found: dict[int, tuple[CodeType, int]] = {}
        # Before 3.11 a code object has no co_qualname, so it's worked out from where the
        # code sits in its file. Code it doesn't find there, such as code made by exec() or
        # code.replace(), is named by co_name and flagged.
        self._qualnames = None if sys.version_info >= (3, 11) else qualnames(module)

    def index(self, code: CodeType, focused: bool) -> int:
        """code's row, added the first time code runs."""
        known = self._found.get(id(code))
        if known is None or known[0] is not code:
            known = self._found[id(code)] = (code, len(self.rows))
            self.rows.append(self._row(code, focused))
        return known[1]

    def qualname(self, code: CodeType) -> str | None:
        """code's qualname, or None if it isn't found in the file (before 3.11 only)."""
        if self._qualnames is None:
            return code.co_qualname  # type: ignore[attr-defined,no-any-return,unused-ignore]
        return self._qualnames.get(code)

    def _row(self, code: CodeType, focused: bool) -> list[Any]:
        flags = _flags(code) | (FnFlag.FOCUSED if focused else 0)
        qualname = self.qualname(code)
        if qualname is None:
            qualname = code.co_name
            flags |= FnFlag.QUALNAME_DERIVED
        return [self.file, qualname, code.co_firstlineno, params(code), int(flags)]


def params(code: CodeType) -> list[str]:
    """A function's parameters as fns gives them: positional names, then keyword-only names,
    then "*name" and "**name"."""
    names = code.co_varnames
    count = code.co_argcount + code.co_kwonlyargcount
    found = list(names[:count])
    if code.co_flags & inspect.CO_VARARGS:
        found.append("*" + names[count])
        count += 1
    if code.co_flags & inspect.CO_VARKEYWORDS:
        found.append("**" + names[count])
    return found


def _flags(code: CodeType) -> int:
    flags = 0
    if code.co_flags & inspect.CO_GENERATOR:
        flags |= FnFlag.GENERATOR
    if code.co_flags & inspect.CO_COROUTINE:
        flags |= FnFlag.COROUTINE
    if code.co_flags & inspect.CO_ASYNC_GENERATOR:
        flags |= FnFlag.ASYNC_GENERATOR
    if code.co_name == "<module>":
        flags |= FnFlag.MODULE_BODY
    elif not code.co_flags & inspect.CO_OPTIMIZED:
        flags |= FnFlag.CLASS_BODY  # the only other code that isn't a function's
    if code.co_name == "<lambda>":
        flags |= FnFlag.LAMBDA
    if code.co_name in _COMPREHENSIONS:
        flags |= FnFlag.COMPREHENSION
    return flags


def qualnames(module: CodeType) -> dict[CodeType, str]:
    """Each code object's qualname in a compiled file, worked out as CPython's compiler names
    code: what a function or lambda defines is function.<locals>.name, what a class or a
    comprehension defines is Class.name, and a function or class whose name its parent
    declares global is name alone. Code objects are found by value, not by (first line, name),
    which nested comprehensions on one line share."""
    found: dict[CodeType, str] = {module: module.co_name}

    def walk(code: CodeType, qualname: str, private: str | None) -> None:
        local = bool(code.co_flags & inspect.CO_OPTIMIZED) and code.co_name not in _COMPREHENSIONS
        base = qualname + (".<locals>." if local else ".")
        declared = {i.argval for i in dis.get_instructions(code) if i.opname == "STORE_GLOBAL"}
        for const in code.co_consts:
            if not isinstance(const, CodeType):
                continue
            name = const.co_name
            named = name != "<lambda>" and name not in _COMPREHENSIONS
            if code is module or (named and _mangled(name, private) in declared):
                child = name
            else:
                child = base + name
            found.setdefault(const, child)
            is_class = not const.co_flags & inspect.CO_OPTIMIZED
            walk(const, child, name if is_class else private)

    walk(module, module.co_name, None)
    return found


def _mangled(name: str, private: str | None) -> str:
    """name as the compiler stores it inside class private's code: __name becomes
    _private__name."""
    if private is None or not name.startswith("__") or name.endswith("__"):
        return name
    stripped = private.lstrip("_")
    return f"_{stripped}{name}" if stripped else name


def tries(text: str) -> list[list[list[int]]]:
    """Each try statement's except clauses, as [header line, first body line, last body line,
    trivial], trivial being 1 for a body that's only pass, ... or continue. Readers use them to
    tell a swallowed exception from a caught one (SPEC.md §5b.12)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    found: list[list[list[int]]] = []
    for node in _walk_in_order(tree):
        if isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            handlers: list[ast.ExceptHandler] = node.handlers  # type: ignore[attr-defined]
            found.append([_clause(handler) for handler in handlers])
    return found


def _clause(handler: ast.ExceptHandler) -> list[int]:
    body = handler.body
    last = body[-1].end_lineno or body[-1].lineno
    trivial = all(_does_nothing(stmt) for stmt in body)
    return [handler.lineno, body[0].lineno, last, int(trivial)]


def _does_nothing(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _walk_in_order(node: ast.AST) -> Iterator[ast.AST]:
    """Every node, in the order it appears in the file (ast.walk goes breadth first)."""
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _walk_in_order(child)
