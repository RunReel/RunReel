"""Which code --focus records line by line (SPEC.md §5b.10)."""

from __future__ import annotations

from pathlib import Path
from types import CodeType

import pytest
from test_tracer import program

from runreel.trace import record, tracer
from runreel.trace.focus import Focus, Spec, module_name

# Code in a small project, as (path relative to the root, qualname).
ORDERS = [
    ("app/orders.py", name)
    for name in [
        "<module>",
        "handle",
        "handle.<locals>.<listcomp>",
        "Order",
        "Order.apply",
        "Order.apply.<locals>.reprice",
        "Order.apply.<locals>.reprice.<locals>.<lambda>",
        "Order.total",
    ]
]
CODE = [*ORDERS, ("app/__init__.py", "setup"), ("app/tax/rates.py", "rate"), ("main.py", "main")]


def focused(*texts: str) -> list[str]:
    """The code a run of main.py with these --focus values records line by line."""
    focus = Focus("main.py", list(texts))
    return [f"{path}:{name}" for path, name in CODE if focus.focused(path, name)]


def test_modules_are_named_from_their_paths() -> None:
    assert [module_name(path) for path in ["app/orders.py", "app/__init__.py", "main.py"]] == [
        "app.orders",
        "app",
        "main",
    ]


def test_with_no_focus_the_entry_file_is_focused() -> None:
    assert focused() == ["main.py:main"]
    assert focused("none") == []
    assert len(focused("all")) == len(CODE)


def test_a_function_brings_the_code_inside_it() -> None:
    assert focused("app.orders.Order.apply") == [
        "app/orders.py:Order.apply",
        "app/orders.py:Order.apply.<locals>.reprice",
        "app/orders.py:Order.apply.<locals>.reprice.<locals>.<lambda>",
    ]
    # A nested function is named without <locals>, and a class brings its methods.
    assert focused("app.orders.Order.apply.reprice") == focused("app/orders.py:Order.apply")[1:]
    assert focused("app.orders.Order")[0] == "app/orders.py:Order"
    assert len(focused("app.orders.Order")) == 5


def test_modules_files_and_globs() -> None:
    whole = [f"{path}:{name}" for path, name in ORDERS]
    assert focused("app.orders") == whole == focused("app/orders.py")
    assert focused("app.orders.Order.*") == whole[4:]
    assert focused("app") == ["app/__init__.py:setup"]
    # app.* is everything in the package: app.orders, app.setup (in __init__), app.tax.rates.
    everything = [*whole, "app/__init__.py:setup", "app/tax/rates.py:rate"]
    assert focused("app.*") == everything == focused("app/*.py")
    assert focused("app/orders.py:handle", "app.tax.rates.rate") == [
        "app/orders.py:handle",
        "app/orders.py:handle.<locals>.<listcomp>",
        "app/tax/rates.py:rate",
    ]
    assert focused("main.main") == ["main.py:main"]  # the entry script by its name
    assert focused(r"app\orders.py:handle") == focused("app/orders.py:handle")
    assert focused("app.orders.Handle") == []  # names are case-sensitive


@pytest.mark.parametrize("text", ["", ".orders", "orders.", "app/orders", "a.txt:f", "a.py:"])
def test_a_spec_that_names_nothing_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="give a"):
        Spec.parse(text)


NESTED = """\
def outer():
    def inner():
        return list(x for x in range(2))

    return inner()


def other():
    return 1
"""


def test_record_takes_focus_values(tmp_path: Path) -> None:
    path = program(tmp_path, NESTED)
    assert record(path, "outer()")["run"]["focus"] == ["prog.py"]  # the default: the whole file
    assert record(path, "outer()", focus=["prog.outer"])["run"]["focus"] == ["prog.outer"]
    with pytest.raises(ValueError, match="needs trace format 2"):
        record(path, "outer()", schema=1, focus=["prog.outer"])
    with pytest.raises(ValueError, match="give a"):  # before the program runs
        record(path, "outer()", focus=["prog/outer"])


def test_the_recorder_decides_each_functions_focus_by_its_qualname(tmp_path: Path) -> None:
    path = program(tmp_path, NESTED)
    module = compile(path.read_text(encoding="utf-8"), str(path), "exec")
    codes, todo = [], [module]
    while todo:
        codes.append(todo.pop())
        todo += [const for const in codes[-1].co_consts if isinstance(const, CodeType)]
    recorder = tracer._RecorderV2(str(path), None, 10, module, ["prog.outer"])
    # Qualnames come from the file's text on 3.10, where code objects don't have them.
    assert sorted(code.co_name for code in codes if recorder.focused(code)) == [
        "<genexpr>",
        "inner",
        "outer",
    ]
    everything = tracer._RecorderV2(str(path), None, 10, module)
    assert all(everything.focused(code) for code in codes)
