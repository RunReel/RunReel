"""Format 2's tables of a run's code (SPEC.md §5b.3): fns, whose qualnames are worked out on
3.10 as CPython's compiler names code, and each file's try statements."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from types import CodeType

import pytest

from runreel.trace.model import FnFlag
from runreel.trace.tables import Fns, params, qualnames, tries

# Code whose qualnames take each of the compiler's rules: functions and lambdas name what they
# define f.<locals>.name, classes and comprehensions Class.name, a name declared global (here
# also one the class mangles) is used alone, and nested comprehensions and lambdas share a
# first line and a name.
NAMES = """\
import functools


def plain(a, b=1, /, c=2, *rest, d, e=3, **options):
    return [[0 for _ in range(a)] for _ in range(b)]


class Outer:
    class Inner:
        def method(self):
            return lambda: (x for x in [lambda: 1])

    @staticmethod
    @functools.lru_cache
    def cached(n):
        return {n: [m for m in range(n)] for n in range(n)}

    def __private(self):
        global hoisted, __hidden

        def hoisted():
            class Local:
                def deep(self):
                    return lambda: lambda: 2

            return Local

        def __hidden():
            pass

        return hoisted


async def ticks():
    yield 1


async def waits():
    return [x async for x in ticks()]


def gen(*args, key):
    yield from (y for y in {z: lambda: z for z in args})
"""


def codes(code: CodeType) -> Iterator[CodeType]:
    """Every code object compiled inside code, each before the code inside it."""
    for const in code.co_consts:
        if isinstance(const, CodeType):
            yield const
            yield from codes(const)


def named(module: CodeType, name: str, line: int | None = None) -> CodeType:
    return next(
        code
        for code in codes(module)
        if code.co_name == name and (line is None or code.co_firstlineno == line)
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="co_qualname is new in 3.11")
def test_qualnames_are_worked_out_as_python_names_code() -> None:
    module = compile(NAMES, "names.py", "exec")
    found = qualnames(module)
    made = [module, *codes(module)]
    qualname = [code.co_qualname for code in made]  # type: ignore[attr-defined,unused-ignore]
    assert [found[code] for code in made] == qualname


def test_each_function_gets_a_row_the_first_time_it_runs() -> None:
    module = compile(NAMES, "names.py", "exec")
    fns = Fns(module, file=2)
    ran = [
        (module, True),
        (named(module, "Outer"), True),
        (named(module, "cached"), True),
        (named(module, "plain"), True),
        (named(module, "plain"), True),
        (named(module, "<lambda>", 24), True),
        (next(codes(named(module, "<lambda>", 24))), True),  # the lambda in that lambda
        (named(module, "Local"), True),
        (named(module, "__hidden"), True),
        (named(module, "ticks"), False),
        (named(module, "gen"), True),
        (named(module, "<genexpr>", 43), True),
    ]
    assert [fns.index(code, focused) for code, focused in ran] == [0, 1, 2, 3, 3, *range(4, 11)]
    focused = FnFlag.FOCUSED
    assert fns.rows == [
        [2, "<module>", 1, [], FnFlag.MODULE_BODY | focused],
        [2, "Outer", 8, [], FnFlag.CLASS_BODY | focused],
        [2, "Outer.cached", 13, ["n"], focused],  # a decorated function's first line
        [2, "plain", 4, ["a", "b", "c", "d", "e", "*rest", "**options"], focused],
        [2, "hoisted.<locals>.Local.deep.<locals>.<lambda>", 24, [], FnFlag.LAMBDA | focused],
        [
            2,
            "hoisted.<locals>.Local.deep.<locals>.<lambda>.<locals>.<lambda>",
            24,
            [],
            FnFlag.LAMBDA | focused,
        ],
        [2, "hoisted.<locals>.Local", 22, [], FnFlag.CLASS_BODY | focused],
        [2, "__hidden", 28, [], focused],
        [2, "ticks", 34, [], FnFlag.ASYNC_GENERATOR],
        [2, "gen", 42, ["key", "*args"], FnFlag.GENERATOR | focused],
        [
            2,
            "gen.<locals>.<genexpr>",
            43,
            [".0"],
            FnFlag.GENERATOR | FnFlag.COMPREHENSION | focused,
        ],
    ]


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="3.12 runs comprehensions inline")
def test_comprehensions_are_named_by_what_they_sit_in() -> None:
    module = compile(NAMES, "names.py", "exec")
    fns = Fns(module)
    made = [code for code in codes(module) if code.co_name in ("<listcomp>", "<dictcomp>")]
    assert [fns.rows[fns.index(code, True)][1] for code in made] == [
        "plain.<locals>.<listcomp>",
        "plain.<locals>.<listcomp>.<listcomp>",
        "Outer.cached.<locals>.<dictcomp>",
        "Outer.cached.<locals>.<dictcomp>.<listcomp>",
        "waits.<locals>.<listcomp>",
        "gen.<locals>.<dictcomp>",
    ]
    assert all(row[4] & FnFlag.COMPREHENSION for row in fns.rows)


def test_code_the_file_doesnt_hold_is_named_by_its_own_name() -> None:
    module = compile(NAMES, "names.py", "exec")
    fns = Fns(module)
    changed = named(module, "plain").replace(co_name="changed")
    _, qualname, _, _, flags = fns.rows[fns.index(changed, True)]
    if sys.version_info < (3, 11):
        assert (qualname, flags) == ("changed", FnFlag.FOCUSED | FnFlag.QUALNAME_DERIVED)
    else:  # replace() keeps co_qualname
        assert (qualname, flags) == ("plain", FnFlag.FOCUSED)


def test_params_list_positional_then_keyword_only_then_the_starred() -> None:
    def keys(*, key: int, value: int = 0) -> None:
        pass

    def anything(*args: int, **kwargs: int) -> None:
        pass

    assert params(keys.__code__) == ["key", "value"]
    assert params(anything.__code__) == ["*args", "**kwargs"]
    assert params((lambda: 0).__code__) == []


TRIES = """\
try:
    a = 1
except ValueError:
    pass
except (KeyError, IndexError) as e:
    a = 2
    b = 3
finally:
    c = 4
for i in range(3):
    try:
        continue
    except Exception:
        try:
            ...
        except:
            continue
try:
    pass
finally:
    pass
"""


def test_tries_list_each_try_statements_except_clauses_in_file_order() -> None:
    assert tries(TRIES) == [
        [[3, 4, 4, 1], [5, 6, 7, 0]],
        [[13, 14, 17, 0]],  # its body is the try inside it
        [[16, 17, 17, 1]],
        [],  # only a finally
    ]
    assert tries('try:\n    pass\nexcept E:\n    "a string does something"\n') == [[[3, 4, 4, 0]]]
    assert tries("def broken(:\n") == []


@pytest.mark.skipif(sys.version_info < (3, 11), reason="except* is new in 3.11")
def test_tries_include_exception_groups() -> None:
    assert tries("try:\n    pass\nexcept* ValueError:\n    pass\n") == [[[3, 4, 4, 1]]]
