"""Trace format 2 (SPEC.md §5b): the codec's round trips, the hand-written sample, the calls
table, and the format 1 fixtures frozen in fixtures/v1 for the decoders to keep reading."""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]  # ships no type stubs
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from strategies import v2_runs, v2_tables
from test_codec import canonical, load_states
from test_schema import VALIDATOR as V1_VALIDATOR

from runreel.trace import (
    CallTable,
    Encoder,
    Frame,
    HeapObject,
    Names,
    State,
    check_version,
    decode,
    dumps,
    iter_states,
    state_at,
)

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
SCHEMA: dict[str, Any] = json.loads(
    (ROOT / "schema" / "trace-v2.schema.json").read_text(encoding="utf-8")
)
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


def sample() -> tuple[dict[str, Any], list[State]]:
    """The hand-written run of fixtures/v2/sample.py: its tables, and the state after each
    step, as the recorder would hand them to an Encoder."""
    data = json.loads((FIXTURES / "v2" / "sample-states.json").read_text(encoding="utf-8"))
    for state in data["states"]:
        state["heap"] = {int(oid): obj for oid, obj in state["heap"].items()}
    return data["trace"], data["states"]


def sample_trace() -> tuple[dict[str, Any], Encoder]:
    head, states = sample()
    encoder = Encoder(head["objs"], min_gap=4, max_gap=8)  # keyframes within so few steps
    for state in states:
        encoder.add(state)
    return json.loads(dumps(head, steps=encoder)), encoder


def stacks(states: list[State]) -> list[list[int]]:
    return [[frame["fid"] for frame in state["stack"]] for state in states]


def test_schema_is_valid_json_schema() -> None:
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_sample_trace_matches_golden_file() -> None:
    expected = json.dumps(sample_trace()[0], indent=2, ensure_ascii=False) + "\n"
    golden = FIXTURES / "v2" / "sample-trace.json"
    if os.environ.get("RUNREEL_UPDATE_GOLDEN"):
        golden.write_text(expected, encoding="utf-8")
    assert golden.read_text(encoding="utf-8") == expected


def test_sample_trace_matches_schema() -> None:
    VALIDATOR.validate(sample_trace()[0])


def test_sample_trace_rebuilds_every_state() -> None:
    trace, _ = sample_trace()
    _, states = sample()
    assert canonical(list(decode(trace))) == canonical(states)
    names = Names(trace)
    for n, state in enumerate(states):
        assert canonical(state_at(trace["steps"], n, names)) == canonical(state)


def test_sample_steps_leave_names_to_the_tables() -> None:
    trace, encoder = sample_trace()
    steps = trace["steps"]
    text = json.dumps(steps)
    assert '"fn"' not in text and '"cls"' not in text and '"exc"' not in text
    assert all("stack" in steps[k] and "st" not in steps[k] for k in encoder.keys)
    assert steps[22]["st"] == [1, 7] and steps[22]["frames"]["7"]["f"] == 4  # check() starts
    assert (steps[10]["how"], steps[10]["ret"]) == ("yield", 0)
    assert steps[11]["how"] == "resume" and steps[12]["x"] == 0
    assert steps[26] == {"ev": "return", "line": 29, "how": "unwind", "x": 1}  # no ret
    assert "how" not in steps[21] and steps[21]["ret"] is None  # a generator's real return
    assert steps[22]["heap"]["5"] == {"t": "seq", "items": []}  # its class is in objs
    gaps = [b - a for a, b in zip(encoder.keys, [*encoder.keys[1:], len(steps)], strict=True)]
    assert encoder.keys[0] == 0 and all(4 <= gap <= 8 for gap in gaps[:-1]) and gaps[-1] <= 8


def test_steps_decode_without_the_tables_but_for_names() -> None:
    trace, _ = sample_trace()
    _, states = sample()
    bare = list(iter_states(trace["steps"]))
    for state in [*bare, *states]:
        for frame in state["stack"]:
            frame["fn"] = ""
            frame.pop("f", None)
        for obj in state["heap"].values():
            obj["cls"] = ""
            obj.pop("c", None)
    assert canonical(bare) == canonical(states)


def test_readers_also_take_a_whole_stack_on_a_delta() -> None:
    trace, _ = sample_trace()
    steps = copy.deepcopy(trace["steps"])
    for step in steps:
        if "st" in step:
            del step["st"]
            step["stack"] = [1, 7] if step["line"] == 27 else [1, 4]
    names = Names(trace)
    assert canonical(list(iter_states(steps, names))) == canonical(list(decode(trace)))


def test_the_sample_calls_table_is_sound() -> None:
    trace, _ = sample_trace()
    _, states = sample()
    calls = CallTable(trace["calls"])
    params = [len(fn[3]) for fn in trace["fns"]]
    assert calls.check(steps=27, stacks=stacks(states), exceptions=2, params=params) == []
    assert calls.start == [0, 0, 2, 6, 11, 19, 22]
    assert calls.parent == [-1, 0, 1, 0, 0, 0, 0]
    assert calls.end == [7, 3, 3, 4, 5, 6, 7]
    assert calls.fid == [1, 2, 3, 4, 4, 4, 7]  # ticks keeps its frame id through two resumes
    assert calls.running(27) == [1] * 6 + [3] * 5 + [4] * 8 + [5] * 3 + [6] * 5
    assert calls.chain(2) == [0, 1, 2]


def _set(column: str, row: int, value: Any) -> Callable[[dict[str, Any]], None]:
    def plant(calls: dict[str, Any]) -> None:
        calls[column][row] = value

    return plant


PLANTED: dict[str, Callable[[dict[str, Any]], None]] = {
    "depth jumps by two": _set("d", 2, 3),
    "a root that isn't first": _set("d", 0, 1),
    "s goes back": _set("s", 4, -2),
    "n runs past the parent": _set("n", 2, 9),
    "n overlaps the next call": _set("n", 3, 7),
    "fr points forward": _set("fr", 4, 3),
    "fr at another function": _set("fr", 6, 3),
    "o says exception, r isn't one": _set("o", 1, 2),
    "o says end not seen, r is set": _set("o", 4, 3),
}


@pytest.mark.parametrize("plant", PLANTED.values(), ids=PLANTED.keys())
def test_the_calls_check_catches_planted_defects(plant: Callable[[dict[str, Any]], None]) -> None:
    trace, _ = sample_trace()
    _, states = sample()
    calls = copy.deepcopy(trace["calls"])
    plant(calls)
    assert CallTable(calls).check(steps=27, stacks=stacks(states), exceptions=2)


def test_the_calls_check_catches_a_stack_that_isnt_the_call_chain() -> None:
    trace, _ = sample_trace()
    _, states = sample()
    wrong = stacks(states)
    wrong[20] = [1, 7]
    problems = CallTable(trace["calls"]).check(stacks=wrong)
    assert problems == ["step 20's stack is [1, 7], but its call chain gives [1, 4]"]


def test_the_calls_check_catches_columns_of_different_lengths() -> None:
    trace, _ = sample_trace()
    calls = copy.deepcopy(trace["calls"])
    calls["a"].pop()
    assert CallTable(calls).check()[0].startswith("the columns' lengths differ")


@settings(max_examples=200)
@given(v2_runs(), st.integers(1, 4), st.integers(0, 4))
def test_decoding_returns_exactly_the_encoded_states(
    run: tuple[list[State], list[int]], min_gap: int, extra: int
) -> None:
    states, objs = run
    encoder = Encoder(objs, min_gap=min_gap, max_gap=min_gap + extra)
    for state in states:
        encoder.add(state)
    steps, names = encoder.steps(), Names(v2_tables(objs))
    assert canonical(list(iter_states(steps, names))) == canonical(states)
    assert canonical([state_at(steps, n, names) for n in range(len(steps))]) == canonical(states)
    assert len(encoder.json().encode()) == encoder.size
    gaps = [b - a for a, b in zip(encoder.keys, encoder.keys[1:], strict=False)]
    assert encoder.keys[:1] == [0] and all(min_gap <= gap <= min_gap + extra for gap in gaps)


@settings(max_examples=100)
@given(v2_runs())
def test_encoded_traces_match_schema(run: tuple[list[State], list[int]]) -> None:
    states, objs = run
    encoder = Encoder(objs, min_gap=2, max_gap=3)
    for state in states:
        encoder.add(state)
    trace, _ = sample_trace()
    trace = {**trace, **v2_tables(objs), "steps": []}
    VALIDATOR.validate(json.loads(dumps(trace, steps=encoder)))


def test_keyframes_are_spaced_by_size() -> None:
    """A keyframe comes once the steps since the last add up to twice its size, but never
    within 100 steps of it, and always within 300."""

    def run(items: int) -> list[int]:
        encoder = Encoder([0])
        for i in range(1000):
            state: State = {
                "ev": "line",
                "line": 1,
                "stack": [{"fid": 1, "fn": "f", "f": 0, "line": 1, "locals": {"i": i}}],
                "heap": {1: {"t": "seq", "cls": "list", "c": 0, "items": list(range(items))}},
            }
            encoder.add(state)
        return encoder.keys

    small = run(5)  # a few bytes of deltas a step against a small keyframe
    assert small == list(range(0, 1000, 100))
    big = run(2000)  # a keyframe of about 10 KB, which the deltas take long to add up to
    assert big == list(range(0, 1000, 300))


def test_formats_other_than_1_and_2_are_refused() -> None:
    assert check_version({"schema": 1}) == 1 and check_version({"schema": 2}) == 2
    for schema in (3, 0, "2", None, True):
        with pytest.raises(ValueError, match="reads trace formats 1 and 2"):
            check_version({"schema": schema})
    with pytest.raises(ValueError):
        list(decode({"schema": 3, "steps": []}))


@pytest.mark.parametrize(
    "golden",
    sorted((FIXTURES / "v1").glob("**/*.json")),
    ids=lambda path: str(path.relative_to(FIXTURES / "v1")),
)
def test_the_frozen_format_1_fixtures_still_decode(golden: Path) -> None:
    """fixtures/v1 keeps format 1 traces for the decoders, now that the examples' goldens are
    format 2. The codec's own fixtures are still format 1, so those copies match them."""
    if golden.name == "sample-states.json":
        assert golden.read_text() == (FIXTURES / "sample-states.json").read_text()
        return
    trace = json.loads(golden.read_text(encoding="utf-8"))
    live = FIXTURES / golden.relative_to(FIXTURES / "v1")
    if live.parent.parent.name != "golden":
        assert golden.read_text() == live.read_text()
    V1_VALIDATOR.validate(trace)
    assert canonical(list(decode(trace))) == canonical(list(iter_states(trace["steps"])))
    if golden.name == "sample-trace.json":
        assert canonical(list(decode(trace))) == canonical(load_states("sample-states.json"))


def test_names_are_the_last_part_of_a_qualified_name() -> None:
    """As format 1 sends them: a function's co_name and a class's __name__."""
    names = Names(
        {
            "fns": [[0, "outer.<locals>.inner", 3, [], 0], [0, "Cart.total", 9, ["self"], 0]],
            "classes": [["app", "Order.Line"], ["app", "Order.Item", "Renamed"]],
            "objs": [1, 0],
        }
    )
    assert names.fns == ["inner", "total"]
    assert names.classes == ["Line", "Renamed"]
    assert (names.class_of(1), names.class_of(2), names.class_of(3), names.class_of(0)) == (
        1,
        0,
        None,
        None,
    )


def test_an_object_whose_class_changes_is_sent_whole_with_its_class() -> None:
    """Same kind, same items, another class: a patch couldn't say so, so the object goes whole,
    with c, since objs gives its old class."""

    def state(c: int, cls: str) -> State:
        frame: Frame = {"fid": 1, "fn": "f", "f": 0, "line": 1, "locals": {"x": {"ref": 1}}}
        obj: HeapObject = {"t": "seq", "cls": cls, "c": c, "items": [1, 2]}
        return {"ev": "line", "line": 1, "stack": [frame], "heap": {1: obj}}

    encoder = Encoder([0])
    encoder.add(state(0, "list"))
    encoder.add(state(2, "deque"))
    steps = encoder.steps()
    assert steps[1]["heap"] == {"1": {"t": "seq", "c": 2, "items": [1, 2]}}
    decoded = list(iter_states(steps, Names(v2_tables([0]))))
    assert [s["heap"][1]["cls"] for s in decoded] == ["list", "deque"]
