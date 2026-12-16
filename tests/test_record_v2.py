"""Recording trace format 2 (SPEC.md §5b): format 1's steps, plus the calls and exceptions
tables, from both event sources."""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import types
from collections.abc import Generator
from pathlib import Path
from typing import Any, cast

import pytest
from test_events import CASES
from test_examples import EXAMPLES, FROZEN
from test_trace_v2 import VALIDATOR
from test_tracer import BACKENDS, PROBES, program

from runreel.trace import (
    CallTable,
    ExceptionFlag,
    State,
    Trace,
    TraceV2,
    decode,
    dumps,
    iter_states,
    record,
    tracer,
)
from runreel.trace.events import Backend
from runreel.trace.serialize import Serializer

ROOT = Path(__file__).parent.parent
SUMMARIES = Path(__file__).parent / "fixtures" / "v2" / "summaries"
# The reviewed summaries: one family for 3.10 and 3.11, and 3.13, which RunReel is developed on.
# Other versions differ from these only where CPython itself does (3.13's sorted() compares
# more often than 3.12's, for one), and on 3.12+ both event sources must write the very same
# trace.
FAMILY = {(3, 10): "py310", (3, 11): "py310", (3, 13): "py313"}.get(sys.version_info[:2])
SUMMARISED = ["generators", "errors", "objects", "asyncio", "resumed generators"]
SUMMARISED += ["throws", "cleanup", "iterators", "retry"]


def v2(trace: TraceV2) -> list[State]:
    """The trace's states, decoded with its tables, as a reader sees them."""
    return list(decode(json.loads(dumps(trace))))


def as_format_1(states: list[State]) -> list[State]:
    """Format 2 states as format 1 records them: without how, x and the table indexes, with
    unwinds returning None, and frame ids counted in the order frames first appear (format 2
    numbers a frame by the row of its first call, so they skip)."""
    order: dict[int, int] = {}
    made = []
    for state in states:
        state = copy.deepcopy(state)
        if state.pop("how", None) == "unwind":
            state["ret"] = None
        state.pop("x", None)
        state.pop("exc", None)
        for frame in state["stack"]:
            frame.pop("f", None)
            frame["fid"] = order.setdefault(frame["fid"], len(order) + 1)
        for obj in state["heap"].values():
            obj.pop("c", None)
        made.append(state)
    return made


def sound(trace: TraceV2) -> list[str]:
    """What's wrong with a recorded trace: its schema, and its calls table against its steps."""
    problems = [error.message for error in VALIDATOR.iter_errors(json.loads(dumps(trace)))]
    stacks = [[frame["fid"] for frame in state["stack"]] for state in v2(trace)]
    return problems + CallTable(trace["calls"]).check(
        steps=len(trace["steps"]),
        stacks=stacks,
        exceptions=len(trace["exceptions"]["cls"]),
        params=[len(fn[3]) for fn in trace["fns"]],
    )


@pytest.mark.parametrize("name", EXAMPLES)
def test_each_example_decodes_to_its_frozen_format_1_states(name: str) -> None:
    trace = record(ROOT / "examples" / f"{name}.py", EXAMPLES[name], schema=2)
    golden: Trace = json.loads((FROZEN / f"{name}.json").read_text(encoding="utf-8"))
    frozen = as_format_1(list(iter_states(golden["steps"])))
    assert as_format_1(v2(trace)) == frozen
    assert sound(trace) == []


@pytest.mark.parametrize("name", [name for name in CASES if "lines" not in CASES[name][2]])
@pytest.mark.parametrize("backend", BACKENDS)
def test_format_2_records_format_1s_steps(name: str, backend: Backend) -> None:
    path, call, options = CASES[name]
    trace = record(path, call, backend=backend, schema=2, **options)
    old = record(path, call, backend=backend, schema=1, **options)
    assert as_format_1(v2(trace)) == as_format_1(list(iter_states(old["steps"])))
    assert sound(trace) == []


def comparable(trace: TraceV2) -> str:
    # Printed forms of functions include memory addresses, which differ between runs.
    return re.sub(r" at 0x[0-9a-f]+", " at 0x…", dumps(trace))


@pytest.mark.parametrize("name", CASES)
def test_both_backends_write_the_same_format_2_trace(name: str) -> None:
    if sys.version_info < (3, 12):
        pytest.skip("sys.monitoring needs Python 3.12+")
    path, call, options = CASES[name]
    by_settrace = record(path, call, backend="settrace", schema=2, **options)
    by_monitoring = record(path, call, backend="monitoring", schema=2, **options)
    assert comparable(by_monitoring) == comparable(by_settrace)


OUTCOMES = {0: "returned", 1: "yielded", 2: "raised", 3: "open"}
FATES = {0: "stopped in row {}", 1: "left the run", 2: "in flight"}


def summary(trace: TraceV2) -> str:
    """Each call's kind and outcome, each exception's fate, and the how of each call and
    return step, to be read and checked by eye."""
    calls, table = trace["calls"], trace["exceptions"]
    lines = ["calls:"]
    for row, fn in enumerate(calls["f"]):
        back = calls["fr"][row]
        kind = "fresh" if not back else "began before" if back < 0 else f"resumes row {row - back}"
        where = "  " * calls["d"][row] + trace["fns"][fn][1]
        lines.append(f"  {row:>2} {where}: {kind}, {OUTCOMES[calls['o'][row]]}")
    lines.append("exceptions:")
    for x, cls in enumerate(table["cls"]):
        fate = FATES[table["fate"][x]].format(table["by"][x])
        context = f", context {table['ctx'][x]}" if table["ctx"][x] >= 0 else ""
        flags = ", ".join(
            flag.name.lower().replace("_", " ")
            for flag in ExceptionFlag
            if flag.name and table["fl"][x] & flag
        )
        lines.append(
            f"  {x:>2} {trace['classes'][cls][1]} at row {table['c'][x]} line {table['ln'][x]}:"
            f" {fate}{context}" + (f" ({flags})" if flags else "")
        )
    hows = [step.get("how", "-") for step in trace["steps"] if step["ev"] in ("call", "return")]
    return "\n".join([*lines, "how: " + " ".join(hows)]) + "\n"


@pytest.mark.parametrize("name", SUMMARISED)
def test_rows_fates_and_hows_match_the_reviewed_summaries(name: str) -> None:
    if FAMILY is None:
        pytest.skip("reviewed for 3.10, 3.11 and 3.13; elsewhere the backends must agree")
    path, call, options = CASES[name]
    made = summary(record(path, call, schema=2, **options))
    expected = SUMMARIES / FAMILY / f"{Path(path).stem}.txt"
    if os.environ.get("RUNREEL_UPDATE_GOLDEN"):
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_text(made, encoding="utf-8")
    assert made == expected.read_text(encoding="utf-8")


@pytest.mark.parametrize("backend", BACKENDS)
def test_recording_format_2_runs_none_of_the_programs_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    """Labels, class rows, exception texts and arguments are read without the program's
    __repr__, __str__, properties or metaclass."""
    called: list[str] = []
    log = types.ModuleType("probe_log")
    vars(log).update(called=called, armed=False)
    monkeypatch.setitem(sys.modules, "probe_log", log)
    text = PROBES + (
        "\n\ndef show(thing):\n    return thing\n\n\n"
        "def again():\n    probe_log.armed = True\n"
        "    for thing in (Loud(), Loud, [1, 2], {'k': 1}, (1, 'a'), Many([3])):\n"
        "        show(thing)\n"
        "    return Loud\n"
    )
    path = program(tmp_path, text)
    trace = record(path, "run()", backend=backend, schema=2)
    shown = record(path, "again()", backend=backend, schema=2)
    assert called == []
    table = trace["exceptions"]
    loud = "<__runreel__.Loud object>"
    assert table["text"] == [f"Oops('bad', {loud})", f"ValueError({loud})", "Oops('final')"]
    assert [fl & ExceptionFlag.TEXT_FROM_ARGS for fl in table["fl"]] == [8, 8, 8]
    assert trace["error"] == {"text": "Oops('final')", "x": 2}
    assert ["__runreel__", "Loud"] in trace["classes"]
    labels = [cast(dict[str, Any], args[0]) for args in shown["calls"]["a"][1:]]
    kind = "<class '__runreel__.Loud'>"
    assert [label.get("p") for label in labels] == [
        None,
        kind,
        "[1, 2]",
        "{'k': 1}",
        "(1, 'a')",
        None,
    ]
    assert "cls" in labels[4] and all("ref" in label for i, label in enumerate(labels) if i != 4)
    assert shown["result"] == labels[1]
    assert sound(trace) == [] and sound(shown) == []


DEEP = """\
def inner(x):
    return x + 1


def outer():
    a = inner(1)
    b = inner(2)
    return a + b


def main():
    return outer()
"""


def lossy(monkeypatch: pytest.MonkeyPatch, event: str, name: str) -> list[int]:
    """Make the recorder miss the first `event` of function `name`."""
    step = tracer._RecorderV2.step
    lost: list[int] = []

    def missing(self: Any, frame: types.FrameType, ev: str, line: int, *rest: Any) -> None:
        if ev == event and frame.f_code.co_name == name and not lost:
            lost.append(line)
            return
        step(self, frame, ev, line, *rest)

    monkeypatch.setattr(tracer._RecorderV2, "step", missing)
    return lost


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_missed_return_is_repaired_and_later_calls_keep_their_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    lost = lossy(monkeypatch, "return", "inner")
    trace = record(program(tmp_path, DEEP), "main()", backend=backend, schema=2)
    assert lost == [2]
    assert trace["resynced"] == 1
    calls = trace["calls"]
    names = [trace["fns"][fn][1] for fn in calls["f"]]
    assert names == ["main", "outer", "inner", "inner"]
    assert calls["d"] == [0, 1, 2, 2]  # the second inner is still outer's
    assert calls["o"] == [0, 0, 3, 0]  # the first one's end was never seen
    assert trace["result"] == 5 and sound(trace) == []


@pytest.mark.parametrize("backend", BACKENDS)
def test_events_of_a_call_that_was_missed_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    lost = lossy(monkeypatch, "call", "inner")
    trace = record(program(tmp_path, DEEP), "main()", backend=backend, schema=2)
    assert lost == [1]
    assert trace["resynced"] == 2  # inner's line and return, which had no entry to go to
    names = [trace["fns"][fn][1] for fn in trace["calls"]["f"]]
    assert names == ["main", "outer", "inner"]
    assert trace["result"] == 5 and sound(trace) == []


def trace_of(tmp_path: Path, text: str, call: str | None = "main()", **options: Any) -> TraceV2:
    trace: TraceV2 = record(program(tmp_path, text), call, schema=2, **options)
    return trace


def test_selected_lines_keep_every_call_return_and_exception(tmp_path: Path) -> None:
    text = (
        "def f(x):\n    y = x + 1\n    z = y * 2\n    return z\n\n\ndef main():\n    return f(1)\n"
    )
    trace = trace_of(tmp_path, text, lines={3})
    steps = [(state["ev"], state["line"]) for state in v2(trace)]
    assert steps == [("call", 7), ("call", 1), ("line", 3), ("return", 4), ("return", 8)]
    assert trace["run"]["lines"] == [[0, 3, 3]]
    assert sound(trace) == []


def test_printed_text_names_the_call_that_printed_it(tmp_path: Path) -> None:
    text = 'print("loading")\n\n\ndef f():\n    print("in f")\n\n\n'
    text += 'def main():\n    f()\n    print("done")\n'
    trace = trace_of(tmp_path, text, call=None)
    assert trace["stdout"] == [[1, "loading\n", 0]]
    trace = trace_of(tmp_path, text)  # the file loads first, unrecorded
    calls = trace["calls"]
    assert [trace["fns"][fn][1] for fn in calls["f"]] == ["main", "f"]
    assert trace["stdout"] == [[-1, "loading\n", -1], [3, "in f\n", 1], [5, "done\n", 0]]


def test_printing_before_any_step_has_no_step_or_call(tmp_path: Path) -> None:
    path = program(tmp_path, "def main():\n    return 1\n")
    trace = record(path, 'print("first") or main()', schema=2)
    assert trace["stdout"] == [[-1, "first\n", -1]]


def test_the_step_limit_leaves_calls_open_and_exceptions_in_flight(tmp_path: Path) -> None:
    text = (
        "def f(n):\n    if n == 0:\n        raise ValueError('bottom')\n    return f(n - 1)\n\n\n"
        "def main():\n    try:\n        return f(3)\n    except ValueError:\n        return 0\n"
    )
    whole = trace_of(tmp_path, text)
    cut = trace_of(tmp_path, text, max_steps=16)
    assert cut["truncated"] == "steps" and "truncated" not in whole
    assert len(cut["steps"]) == 16
    assert cut["calls"]["o"] == [3, 3, 3, 3, 3]
    assert cut["exceptions"]["fate"] == [2]  # raised at the last step, so never stopped
    assert whole["exceptions"]["fate"] == [0] and whole["exceptions"]["by"] == [0]
    assert sound(cut) == [] and sound(whole) == []


def test_the_error_points_at_its_exception_if_it_reached_the_code(tmp_path: Path) -> None:
    text = "def main():\n    return {}['missing']\n\n\ndef fine():\n    return [1, 2]\n"
    trace = trace_of(tmp_path, text)
    assert trace["error"] == {"text": "KeyError: 'missing'", "x": 0}
    assert trace["exceptions"]["fate"] == [1]
    assert trace["exceptions"]["fl"] == [0]
    elsewhere = trace_of(tmp_path, text, call="fine() + undefined")
    assert elsewhere["error"]["x"] == -1  # raised by the call expression, outside the file
    assert trace_of(tmp_path, text, call="fine()")["result"] == {"ref": 1, "p": "[1, 2]"}


def test_an_exception_from_a_library_call_is_marked_as_such(tmp_path: Path) -> None:
    text = "def main():\n    try:\n        int('x')\n    except ValueError:\n        return 0\n"
    trace = trace_of(tmp_path, text)
    assert trace["exceptions"]["fl"] == [ExceptionFlag.AT_CALL]
    assert trace["exceptions"]["text"] == ["invalid literal for int() with base 10: 'x'"]


def test_exceptions_past_the_tables_limit_are_counted_and_have_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tracer, "MAX_EXCEPTIONS", 2)
    text = (
        "def bad(n):\n    raise ValueError(n)\n\n\n"
        "def main():\n    for n in range(3):\n        try:\n            bad(n)\n"
        "        except ValueError:\n            pass\n    bad(9)\n"
    )
    trace = trace_of(tmp_path, text)
    table, calls = trace["exceptions"], trace["calls"]
    assert table["text"] == ["0", "1"] and table["fate"] == [0, 0]
    assert trace["limits"]["over"] == {"exceptions": 2}
    assert list(zip(calls["o"], calls["r"], strict=True)) == [
        (2, -1),
        (2, 0),
        (2, 1),
        (2, -1),
        (2, -1),
    ]
    xs = [state["x"] for state in v2(trace) if "x" in state]
    assert xs == [0, 0, 0, 1, 1, 1, -1, -1, -1, -1, -1, -1, -1]
    assert trace["error"] == {"text": "ValueError: 9", "x": -1}
    assert sound(trace) == []


def test_frames_carry_their_function_and_objects_their_class(tmp_path: Path) -> None:
    text = "class Box:\n    def __init__(self, v):\n        self.v = [v]\n\n\n"
    text += "def main():\n    return Box(1)\n"
    trace = trace_of(tmp_path, text)
    assert trace["fns"][:2] == [
        [0, "main", 6, [], 0x80],
        [0, "Box.__init__", 2, ["self", "v"], 0x80],
    ]
    box, items = trace["objs"][:2]
    assert trace["classes"][box] == ["__runreel__", "Box"]
    assert trace["classes"][items] == ["builtins", "list"]
    made = v2(trace)[-2]  # Box.__init__ returns
    assert made["stack"][-1]["f"] == 1 and made["heap"][1]["cls"] == "Box"


def test_objects_past_the_limit_are_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        tracer, "Serializer", lambda **options: Serializer(max_objects=3, **options)
    )
    text = "def main():\n    a = [[i] for i in range(5)]\n    return len(a)\n"
    old = record(program(tmp_path, text), "main()", schema=1)
    new = trace_of(tmp_path, text)
    assert max(len(state["heap"]) for state in iter_states(old["steps"])) == 6  # 3 placeholders
    assert max(len(state["heap"]) for state in v2(new)) == 3
    assert new["limits"]["objects"] == 3


def test_a_sweep_lets_go_of_suspended_frames_whose_generator_is_gone() -> None:
    def frames() -> Generator[types.FrameType, None, None]:
        yield sys._getframe()

    recorder = tracer._RecorderV2(__file__, None, 10, compile("", __file__, "exec"))
    alive, dead = frames(), frames()
    recorder._suspend(next(alive), 0)
    recorder._suspend(next(dead), 1)
    del dead  # closed and collected while the recorder still holds its frame
    recorder._sweep()
    assert [first for _, first in recorder._suspended.values()] == [0]
    alive.close()
