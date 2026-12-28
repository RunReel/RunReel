"""Which code --focus records line by line (SPEC.md §5b.10)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import CodeType
from typing import Any, cast

import pytest
from test_events import CASES
from test_record_v2 import comparable, sound
from test_tracer import BACKENDS, program

from runreel.trace import ExceptionFlag, FnFlag, TraceV2, decode, record, tracer
from runreel.trace.events import Backend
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


SHOP = """\
def build(n):
    squares = []
    for i in range(n):
        squares.append(i * i)
    return squares


def total(xs):
    t = 0
    for x in xs:
        t += x
    return t


def main():
    xs = build(3)
    return total(xs)
"""


def test_code_outside_the_focus_is_recorded_as_calls_without_lines(tmp_path: Path) -> None:
    trace = record(program(tmp_path, SHOP), "main()", focus=["prog.total"])
    assert sound(trace) == []
    fns, calls = trace["fns"], trace["calls"]
    assert [(fns[f][1], bool(fns[f][4] & FnFlag.FOCUSED)) for f in calls["f"]] == [
        ("main", False),
        ("build", False),
        ("total", True),
    ]
    steps = len(trace["steps"])
    assert calls["n"] == [steps, 0, steps]  # build ran without a step; total's are main's too
    assert [calls["a"][1], calls["o"][1]] == [[3], 0]
    states = list(decode(trace))
    # Only total's lines, with main's frame below it, holding what build returned.
    assert {state["stack"][-1]["fn"] for state in states} == {"total"}
    assert {tuple(frame["fn"] for frame in state["stack"]) for state in states} == {
        ("main", "total")
    }
    assert "xs" in states[0]["stack"][0]["locals"]
    nothing = record(program(tmp_path, SHOP), "main()", focus=["none"])
    assert nothing["steps"] == [] and nothing["calls"]["n"] == [0, 0, 0]
    assert nothing["calls"]["o"] == [0, 0, 0] and sound(nothing) == []


@pytest.mark.parametrize("name", CASES)
def test_both_backends_record_calls_without_lines_alike(name: str) -> None:
    if sys.version_info < (3, 12):
        pytest.skip("sys.monitoring needs Python 3.12+")
    path, call, options = CASES[name]
    for focus in (["none"], [f"{Path(path).stem}.main"]):
        by_settrace = record(path, call, backend="settrace", focus=focus, **options)
        by_monitoring = record(path, call, backend="monitoring", focus=focus, **options)
        assert comparable(by_monitoring) == comparable(by_settrace), focus
        assert sound(by_monitoring) == [], focus


BELOW = """\
def check(v):
    return v


def helper(k):
    return check(k)


def main():
    return check(helper(1) + (n := 3)) + n
"""


def test_a_frame_returned_to_without_a_step_is_read_again(tmp_path: Path) -> None:
    trace = record(program(tmp_path, BELOW), "main()", focus=["prog.check"])
    calls = [state for state in decode(trace) if state["ev"] == "call"]
    assert [[frame["fn"] for frame in state["stack"]] for state in calls] == [
        ["main", "helper", "check"],
        ["main", "check"],
    ]
    # helper returned to main without a step, and main set n before calling check again.
    assert calls[1]["stack"][0]["locals"] == {"n": 3}


def without_lines(trace: TraceV2) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """The outermost call's rows in calls and exceptions, as a run without lines records them:
    without step counts or internal exceptions, and with labels that don't depend on the order
    objects and classes were first met in. What runs after the outermost call is left out: the
    recorder keeps the objects that steps show alive, so with lines, generators are finalised
    later."""
    calls, table, classes = trace["calls"], trace["exceptions"], trace["classes"]
    end = next((row for row, d in enumerate(calls["d"]) if row and not d), len(calls["d"]))
    kept = [
        x
        for x, flags in enumerate(table["fl"])
        if table["c"][x] < end and not flags & ExceptionFlag.INTERNAL
    ]
    renumbered = {-1: -1} | {x: i for i, x in enumerate(kept)}

    def plain(label: Any) -> Any:
        if isinstance(label, list):
            return [plain(item) for item in label]
        if isinstance(label, dict) and "cls" in label:
            return {**label, "cls": classes[label["cls"]][1]}
        if isinstance(label, dict):
            return {key: value for key, value in label.items() if key != "ref"}
        return label

    def call(row: int) -> tuple[Any, ...]:
        outcome, result = calls["o"][row], calls["r"][row]
        result = renumbered.get(cast(int, result)) if outcome == 2 else plain(result)
        where = calls["d"][row], calls["fr"][row], calls["ln"][row]
        return trace["fns"][calls["f"][row]][1], *where, plain(calls["a"][row]), outcome, result

    def exception(x: int) -> tuple[Any, ...]:
        where = table["c"][x], table["ln"][x], table["fate"][x], table["by"][x]
        cls, ctx = classes[table["cls"][x]][1], renumbered.get(table["ctx"][x])
        return cls, table["text"][x], *where, ctx, table["fl"][x]

    return [call(row) for row in range(end)], [exception(x) for x in kept]


@pytest.mark.parametrize("name", [name for name in CASES if name != "truncated"])
@pytest.mark.parametrize("backend", BACKENDS)
def test_leaving_lines_out_changes_no_call_or_exception(name: str, backend: Backend) -> None:
    path, call, options = CASES[name]
    options = {key: value for key, value in options.items() if key != "lines"}
    with_lines = record(path, call, backend=backend, **options)
    none = record(path, call, backend=backend, focus=["none"], **options)
    assert without_lines(none) == without_lines(with_lines)
    assert not [flags for flags in none["exceptions"]["fl"] if flags & ExceptionFlag.INTERNAL]


@pytest.fixture
def lines_sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The function each line event the recorder is sent is in."""
    sent: list[str] = []
    step = tracer._RecorderV2.step

    def counted(self: tracer._RecorderV2, frame: Any, event: str, *rest: Any) -> None:
        if event == "line":
            sent.append(frame.f_code.co_name)
        step(self, frame, event, *rest)

    monkeypatch.setattr(tracer._RecorderV2, "step", counted)
    return sent


@pytest.mark.parametrize("backend", BACKENDS)
def test_code_without_lines_sends_no_line_events(
    tmp_path: Path, lines_sent: list[str], backend: Backend
) -> None:
    record(program(tmp_path, SHOP), "main()", backend=backend, focus=["prog.total"])
    assert set(lines_sent) == {"total"}


CATCHER = """\
def numbers():
    yield 1
    return "done"  # so the loop's end raises a StopIteration of its own


def catcher():
    total = 0
    for n in numbers():
        total += n
    while True:
        try:
            yield total
        except KeyError:
            total += 1
            total += 2


def safe():
    try:
        raise KeyError
    except KeyError:
        return 1


def main():
    c = catcher()
    next(c)
    c.throw(KeyError)
    c.throw(KeyError)
    return safe()
"""


def test_settrace_sends_one_line_to_see_a_generator_catch(
    tmp_path: Path, lines_sent: list[str]
) -> None:
    trace = record(program(tmp_path, CATCHER), "main()", backend="settrace", focus=["prog.main"])
    # The first line of each handler that caught a throw(): none of the rest of it, nor after
    # the loop's StopIteration, nor in safe(), which can't yield.
    assert [name for name in lines_sent if name != "main"] == ["catcher", "catcher"]
    calls, fns = trace["calls"], trace["fns"]
    caught = [calls["o"][row] for row, fn in enumerate(calls["f"]) if fns[fn][1] == "catcher"]
    assert caught == [1, 1, 1]  # each yielded, so it was caught: not unwound by the exception
