from __future__ import annotations

import asyncio
import json
import math
import sys
from collections import deque, namedtuple
from collections.abc import AsyncIterator, Iterator
from typing import Any, Generic, TypeVar

import pytest
from hypothesis import given
from hypothesis import strategies as st

from runreel.trace.model import HeapObject, Value
from runreel.trace.serialize import (
    MAX_REPR,
    MAX_STR,
    Serializer,
    described,
    exception_text,
    printed,
)


def snapshot(*roots: object, **options: Any) -> tuple[list[Value], dict[int, HeapObject]]:
    serializer = Serializer(**options)
    values = [serializer.value(root) for root in roots]
    return values, serializer.heap()


def test_scalars_stay_inline_and_special_numbers_are_tagged() -> None:
    values, heap = snapshot(None, True, 7, -2.5, "hi", math.inf, -math.inf, math.nan, 2**60)
    assert values == [
        None,
        True,
        7,
        -2.5,
        "hi",
        {"inf": 1},
        {"inf": -1},
        {"nan": 1},
        {"bigint": str(2**60)},
    ]
    assert heap == {}


def test_floats_a_json_reader_would_print_differently_keep_their_text() -> None:
    values, _ = snapshot(1.0, -0.0, 0.5, 1e-05, 0.0001, 1.5e16, 123456789012345.6)
    assert values == [
        {"float": "1.0"},
        {"float": "-0.0"},
        0.5,
        {"float": "1e-05"},
        0.0001,
        {"float": "1.5e+16"},
        123456789012345.6,
    ]


def test_an_int_too_long_to_print_is_described_by_its_digits() -> None:
    if not hasattr(sys, "set_int_max_str_digits"):
        pytest.skip("this Python prints ints of any length")
    values, heap = snapshot(10**5000, -(10**5000 - 1))
    assert [heap[v["ref"]]["v"] for v in values] == [  # type: ignore[index]
        "<int with 5,001 digits>",
        "<int with 5,000 digits>",
    ]


def test_only_an_address_that_ends_a_printed_form_is_dropped() -> None:
    values, heap = snapshot(b"jump at 0x1f", object())
    assert [heap[v["ref"]]["v"] for v in values] == [  # type: ignore[index]
        "b'jump at 0x1f'",
        "<object object>",
    ]


def test_long_strings_are_cut() -> None:
    (value,), _ = snapshot("x" * (MAX_STR + 5))
    assert value == "x" * MAX_STR + "…"


def test_built_in_containers_print_as_python_prints_them() -> None:
    # printed() writes these out itself, so what they hold can't print an environment's values.
    looped: list[object] = [1]
    looped.append(looped)
    nested: dict[str, object] = {}
    nested["self"] = nested
    for value in [
        [],
        (),
        set(),
        frozenset(),
        {},
        (1,),
        (1, "a"),
        [1, [2, "b"], (3.5, None)],
        {"k": (1, 2.0), 2: [True]},
        {7},
        frozenset({8}),
        looped,
        nested,
        b"raw",
    ]:
        assert printed(value) == repr(value), value
    long = list(range(200))
    assert printed(long) == repr(long)[:MAX_REPR] + "…"


def test_containers_become_heap_objects() -> None:
    values, heap = snapshot([1, 2], (3,), {4}, deque([5]), {"k": [6]})
    assert values == [{"ref": 1}, {"ref": 2}, {"ref": 3}, {"ref": 4}, {"ref": 5}]
    assert heap == {
        1: {"t": "seq", "cls": "list", "items": [1, 2]},
        2: {"t": "seq", "cls": "tuple", "items": [3]},
        3: {"t": "seq", "cls": "set", "items": [4]},
        4: {"t": "seq", "cls": "deque", "items": [5]},
        5: {"t": "map", "cls": "dict", "items": [["k", {"ref": 6}]]},
        6: {"t": "seq", "cls": "list", "items": [6]},
    }


def test_shared_objects_and_cycles_get_one_id() -> None:
    inner: list[Any] = []
    outer = [inner, inner]
    outer.append(outer)
    values, heap = snapshot(outer, inner)
    assert values == [{"ref": 1}, {"ref": 2}]
    assert heap == {
        1: {"t": "seq", "cls": "list", "items": [{"ref": 2}, {"ref": 2}, {"ref": 1}]},
        2: {"t": "seq", "cls": "list", "items": []},
    }


def test_instances_namedtuples_and_slots_become_fields() -> None:
    class Node:
        def __init__(self) -> None:
            self.val, self.next = 1, None

    class Slotted:
        __slots__ = ("x", "y")

        def __init__(self) -> None:
            self.x = 2  # y is never set, so it isn't shown

    Point = namedtuple("Point", "x y")
    _, heap = snapshot(Node(), Slotted(), Point(3, 4), len)
    assert heap == {
        1: {"t": "obj", "cls": "Node", "fields": {"val": 1, "next": None}},
        2: {"t": "obj", "cls": "Slotted", "fields": {"x": 2}},
        3: {"t": "obj", "cls": "Point", "fields": {"x": 3, "y": 4}},
        4: {"t": "repr", "cls": "builtin_function_or_method", "v": "<built-in function len>"},
    }


def test_caps_count_what_is_left_out() -> None:
    _, heap = snapshot(list(range(10)), {i: i for i in range(10)}, max_items=3)
    assert heap[1] == {"t": "seq", "cls": "list", "items": [0, 1, 2], "more": 7}
    assert heap[2] == {"t": "map", "cls": "dict", "items": [[0, 0], [1, 1], [2, 2]], "more": 7}
    _, heap = snapshot([[1], [2], [3]], max_objects=2)
    assert heap[3] == {"t": "repr", "cls": "list", "v": "(not shown: over 2 objects)"}


def test_ids_stay_stable_and_unchanged_objects_are_reused() -> None:
    serializer = Serializer()
    a, b = [1, 2], {"x": 1}
    serializer.value(a), serializer.value(b)
    first = serializer.heap()
    serializer.value(b), serializer.value(a)  # a different order must not change the ids
    second = serializer.heap()
    assert second[1] is first[1] and second[2] is first[2]
    a.append(3)
    b["x"] = 2
    serializer.value(a), serializer.value(b)
    third = serializer.heap()
    assert third[1] == {"t": "seq", "cls": "list", "items": [1, 2, 3]}
    assert third[2] == {"t": "map", "cls": "dict", "items": [["x", 2]]}
    assert serializer.value(a) is serializer.value(a)  # one {"ref": id} object per id


def test_an_unchanged_object_still_keeps_what_it_refers_to() -> None:
    serializer = Serializer()
    outer = [[1]]
    serializer.value(outer)
    serializer.heap()
    serializer.value(outer)
    assert set(serializer.heap()) == {1, 2}


def test_a_field_renamed_with_the_same_value_is_not_mistaken_for_unchanged() -> None:
    class Box:
        pass

    box = Box()
    box.a = 1  # type: ignore[attr-defined]
    serializer = Serializer()
    serializer.value(box)
    serializer.heap()
    del box.a  # type: ignore[attr-defined]
    box.b = 1  # type: ignore[attr-defined]
    serializer.value(box)
    assert serializer.heap()[1] == {"t": "obj", "cls": "Box", "fields": {"b": 1}}


def test_a_step_where_nothing_changed_gets_the_same_heap_back() -> None:
    serializer = Serializer()
    rows = [{"n": i} for i in range(3)]
    serializer.value(rows)
    first = serializer.heap()
    serializer.value(rows[1])  # reached another way too, as by a loop variable
    serializer.value(rows)
    assert serializer.heap() is first
    rows[2]["n"] = -1
    serializer.value(rows)
    changed = serializer.heap()
    assert changed is not first and changed[1] is first[1] and changed[4] is not first[4]


def test_values_that_are_equal_but_not_the_same_still_count_as_changes() -> None:
    serializer = Serializer()
    row: dict[str, object] = {"n": 1}
    nested: list[Any] = [0, [2]]
    serializer.value(row), serializer.value(nested)
    serializer.heap()
    row["n"] = 1.0  # equal to 1, but it has to be sent, as 1.0
    nested[1] = list(nested[1])  # an equal copy is another object, with an id of its own
    serializer.value(row), serializer.value(nested)
    heap = serializer.heap()
    assert heap[1]["items"][0][1] == {"float": "1.0"}
    assert heap[2]["items"] == [0, {"ref": 4}]


def test_an_object_whose_class_changes_is_sent_again() -> None:
    class Before:
        pass

    class After:
        pass

    thing: object = Before()
    serializer = Serializer()
    serializer.value(thing)
    serializer.heap()
    thing.__class__ = After
    serializer.value(thing)
    assert serializer.heap()[1]["cls"] == "After"


Pair = namedtuple("Pair", "a b")


class Box:
    extra: object  # set and deleted by the edits below

    def __init__(self, value: object) -> None:
        self.value = value


class Slotted:
    __slots__ = ("extra", "value")
    extra: object
    value: object

    def __init__(self, value: object) -> None:
        self.value = value


class Guarded(Box):
    def __getattribute__(self, name: str) -> object:
        return object.__getattribute__(self, name)


class Shadowed(Box):
    @property
    def value(self) -> object:  # type: ignore[override]  # shadows __dict__["value"]
        return ("seen through a property", self.__dict__["value"])

    def __init__(self, value: object) -> None:
        self.__dict__["value"] = value


SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-2, 2),
    st.sampled_from([1.0, 0.0, -0.0, 2.5, math.inf, math.nan, "a", "ab"]),
)
NESTED = st.recursive(
    SCALARS,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.dictionaries(st.sampled_from(["k", "j", 1, 2]), inner, max_size=4),
        st.tuples(inner, inner),
        st.frozensets(st.integers(0, 5), max_size=3),
        st.sets(st.integers(0, 5), max_size=3),
        st.builds(Pair, inner, inner),
        st.builds(Box, inner),
        st.builds(Slotted, inner),
        st.builds(Guarded, inner),
        st.builds(Shadowed, inner),
    ),
    max_leaves=12,
)


def mutable(root: object) -> list[Any]:
    """Every object reachable from root that an edit can change, in a fixed order."""
    found: list[Any] = []
    stack, seen = [root], set()
    while stack:
        x = stack.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, (list, dict, set, Box, Slotted)):
            found.append(x)
        if isinstance(x, dict):
            stack.extend(x.values())
        elif isinstance(x, (list, tuple)):
            stack.extend(x)
        elif isinstance(x, Box):
            stack.append(x.__dict__["value"])
        elif isinstance(x, Slotted):
            stack.append(x.value)
    return found


def edit(x: Any, op: int, where: int, new: object) -> None:
    """One change to x of the kinds a program makes, including ones that keep its size and
    even its values by ==, which only an identity check can see."""
    if isinstance(x, list):
        if op == 0 or not x:
            x.append(new)
        elif op == 1:
            x.pop(where % len(x))
        elif op == 2:
            x[where % len(x)] = new
        elif op == 3:
            x[0], x[-1] = x[-1], x[0]
        elif op == 4:
            x.extend(range(250))  # past the 200 items shown
        elif op == 5:  # equal by ==, but another type: 1, then 1.0, then True, then 1
            x[0] = 1.0 if type(x[0]) is int else True if type(x[0]) is float else 1
        else:
            x[0] = list(x[0]) if isinstance(x[0], list) else -0.0  # an equal copy
    elif isinstance(x, dict):
        if op == 0 or not x:
            x["k"] = new
        elif op == 1:
            del x[next(iter(x))]
        elif op == 2:
            key = next(iter(x))
            x["renamed" if key != "renamed" else "k"] = x.pop(key)  # same value, new key
        elif op == 3:
            key = next(iter(x))
            x[key] = x.pop(key)  # same keys and values, new order
        elif op == 4:
            x.update((n, n) for n in range(300))
        else:
            x[1] = True if x.get(1) is not True else 1
    elif isinstance(x, set):
        (x.add if op % 2 else x.discard)(where)
    elif isinstance(x, Shadowed):
        x.__dict__["value"] = new
    elif isinstance(x, Box):
        if op < 3:
            x.value = new
        elif op < 5:
            x.extra = new
        elif hasattr(x, "extra"):
            del x.extra
    elif isinstance(x, Slotted):
        if op < 3:
            x.value = new
        else:
            x.extra = new


def canonical(value: Value, heap: dict[int, HeapObject]) -> str:
    """value and heap with each id replaced by the order it's first reached in, so two
    serializers that numbered the same objects differently can be compared."""
    order: dict[int, int] = {}
    reached: list[int] = []

    def renamed(v: Any) -> Any:
        if isinstance(v, dict) and "ref" in v:
            if v["ref"] not in order:
                order[v["ref"]] = len(order)
                reached.append(v["ref"])
            return {"ref": order[v["ref"]]}
        if isinstance(v, list):  # a map's [key, value] pair
            return [renamed(item) for item in v]
        return v

    root = renamed(value)
    objects = []
    for oid in reached:  # grows as it's walked, until everything reachable has been seen
        obj: dict[str, Any] = dict(heap[oid])
        if "items" in obj:
            obj["items"] = renamed(obj["items"])
        if "fields" in obj:
            obj["fields"] = {name: renamed(v) for name, v in obj["fields"].items()}
        objects.append(obj)
    assert len(objects) == len(heap)  # and nothing else is in the heap
    return json.dumps([root, objects], sort_keys=True)


@given(NESTED, st.data())
def test_checking_in_place_never_misses_a_change(tree: object, data: st.DataObject) -> None:
    # Compared at every step with a new serializer, which has nothing it could reuse.
    root = [tree]
    serializer = Serializer()

    def same_as_from_scratch() -> bool:
        fresh = Serializer()
        now = canonical(serializer.value(root), serializer.heap())
        return now == canonical(fresh.value(root), fresh.heap())

    assert same_as_from_scratch()
    for _ in range(data.draw(st.integers(0, 20))):
        target = data.draw(st.sampled_from(mutable(root)))
        edit(target, data.draw(st.integers(0, 6)), data.draw(st.integers(0, 6)), data.draw(NESTED))
        assert same_as_from_scratch()


def test_reading_an_object_runs_none_of_its_own_code() -> None:
    called: list[str] = []

    class Loud(list[int]):
        def __len__(self) -> int:
            called.append("len")
            raise RuntimeError

        def __iter__(self) -> Iterator[int]:
            called.append("iter")
            raise RuntimeError

    class LoudMap(dict[str, int]):
        def __len__(self) -> int:
            called.append("len")
            raise RuntimeError

        def keys(self) -> Any:
            called.append("keys")
            raise RuntimeError

        def values(self) -> Any:
            called.append("values")
            raise RuntimeError

    class Guarded:
        def __init__(self) -> None:
            self.size = 3

        def __getattribute__(self, name: str) -> Any:
            called.append(name)
            return object.__getattribute__(self, name)

    class Hidden:
        def __init__(self) -> None:
            self.__dict__["size"] = 3

        @property
        def size(self) -> int:  # what getattr would find instead of the stored 3
            called.append("size")
            return 99

    roots: list[Any] = [Loud([1, 2]), LoudMap({"a": 1}), Guarded(), Hidden()]
    serializer = Serializer()
    for root in roots:
        serializer.value(root)
    first = serializer.heap()
    roots[0].append(3)
    roots[1]["b"] = 2  # both changed, so the next step reads them again
    for root in roots:
        serializer.value(root)
    second = serializer.heap()
    assert called == []
    assert (first[1]["items"], second[1]["items"]) == ([1, 2], [1, 2, 3])
    assert second[2]["items"] == [["a", 1], ["b", 2]]
    assert first[3]["fields"] == first[4]["fields"] == {"size": 3}


def test_a_plain_class_with_its_own_len_or_iter_is_read_through_its_fields() -> None:
    """A class that defines __len__, __iter__, keys or values without being a built-in
    container, such as a linked list or a graph class, is an object like any other. Looking
    for a container to read it through used to raise StopIteration into the program."""

    class Stack:
        def __init__(self) -> None:
            self.items = [1, 2]

        def __len__(self) -> int:
            raise RuntimeError

        def __iter__(self) -> Iterator[int]:
            raise RuntimeError

    class Graph:
        def __init__(self) -> None:
            self.adj = {1: [2]}

        def keys(self) -> Any:
            raise RuntimeError

        def values(self) -> Any:
            raise RuntimeError

    item = TypeVar("item")

    class Box(Generic[item]):
        pass

    values, heap = snapshot(Stack(), Graph(), Box[int]())  # Box[int]() keeps its alias
    stack, graph, box = (heap[v["ref"]] for v in values if isinstance(v, dict))
    assert stack["t"] == graph["t"] == box["t"] == "obj"
    assert set(stack["fields"]) == {"items"} and set(graph["fields"]) == {"adj"}
    assert "__orig_class__" in box["fields"]


def test_an_object_without_a_usable_dict_is_shown_printed() -> None:
    # A subclass of asyncio's C Future reports a __dictoffset__, but has no __dict__ to read.
    # Future's own printed form is written in Python and prints its callbacks, which can be
    # the program's, so it's named instead.
    class Pending(asyncio.Future[int]):
        pass

    loop = asyncio.new_event_loop()
    try:
        _, heap = snapshot(Pending(loop=loop))
    finally:
        loop.close()
    name = f"<{Pending.__module__}.{Pending.__qualname__} object>"
    assert heap[1] == {"t": "repr", "cls": "Pending", "v": name}


def test_printed_forms_leave_out_memory_addresses() -> None:
    def outer() -> object:
        return lambda: None

    def numbers() -> object:
        yield 1

    values, heap = snapshot(outer, outer(), numbers(), iter([1]))
    printed = []
    for value in values:
        assert isinstance(value, dict)
        printed.append(heap[value["ref"]]["v"])
    assert printed[0].startswith("<function test_printed_forms_leave_out_memory_addresses.")
    assert printed[1].endswith(".outer.<locals>.<lambda>>")
    assert printed[2].endswith(".numbers>")
    assert printed[3] == "<list_iterator object>"
    assert not any(" at 0x" in text for text in printed)


def test_describing_values_runs_none_of_the_programs_code() -> None:
    called: list[str] = []

    class Meta(type):
        def __getattribute__(cls, name: str) -> Any:
            called.append(f"class.{name}")
            return type.__getattribute__(cls, name)

        def __getattr__(cls, name: str) -> Any:
            called.append(f"class.{name}, missing")
            raise AttributeError(name)

        def __eq__(cls, other: object) -> bool:
            called.append("class ==")
            return cls is other

        def __hash__(cls) -> int:
            called.append("hash(class)")
            return 0

        def __repr__(cls) -> str:
            called.append("repr(class)")
            return "Meta"

    class Loud(metaclass=Meta):
        def __repr__(self) -> str:
            called.append("repr")
            return "loud"

        def __str__(self) -> str:
            called.append("str")
            return "loud"

        def method(self) -> None:
            pass

    class Bare(metaclass=Meta):  # no __dict__ and no slots, so it's shown printed
        __slots__ = ()

        def __repr__(self) -> str:
            called.append("repr")
            return "bare"

    class Many(list[int], metaclass=Meta):
        pass

    class Table(dict[str, int], metaclass=Meta):
        pass

    class Pair(tuple[int, int], metaclass=Meta):
        _fields = ("a", "b")

    class Oops(Exception, metaclass=Meta):
        def __str__(self) -> str:
            called.append("str")
            return "oops"

    loud = Loud()
    roots: list[Any] = [
        loud,
        loud.method,
        Loud,
        Bare(),
        Many([1, 2]),
        Table(a=1),
        Pair((1, 2)),
        {"k": loud}.items(),
        Oops("bad", loud),
    ]
    where = f"{__name__}.test_describing_values_runs_none_of_the_programs_code.<locals>"
    called.clear()
    serializer = Serializer()
    for _ in range(2):  # the second time, from what was sent the first
        values = [serializer.value(root) for root in roots]
        heap = serializer.heap()
    texts = [printed(root) for root in roots]
    error = described(roots[-1])
    assert called == []
    shown = [heap[value["ref"]] for value in values if isinstance(value, dict)]
    assert [(obj["t"], obj["cls"]) for obj in shown] == [
        ("obj", "Loud"),
        ("repr", "method"),
        ("repr", "Meta"),
        ("repr", "Bare"),
        ("seq", "Many"),
        ("map", "Table"),
        ("obj", "Pair"),
        ("repr", "dict_items"),
        ("obj", "Oops"),
    ]
    assert shown[6]["fields"] == {"a": 1, "b": 2}
    loud_text = f"<{where}.Loud object>"
    assert texts[:4] == [
        loud_text,
        f"<bound method {where.removeprefix(__name__ + '.')}.Loud.method of {loud_text}>",
        f"<class '{where}.Loud'>",
        f"<{where}.Bare object>",
    ]
    assert texts[7] == f"dict_items([('k', {loud_text})])"
    assert texts[8] == error == f"Oops('bad', {loud_text})"


def test_printed_forms_name_what_they_cant_show() -> None:
    """Functions, methods, classes and modules print by name, as Python prints them but without
    addresses or file paths, and an object print() can't show as <module.Class object>."""

    class Point:
        def move(self) -> None:
            pass

    async def ticks() -> AsyncIterator[int]:
        yield 1

    async def wait() -> None:
        pass

    local = "test_printed_forms_name_what_they_cant_show.<locals>"
    point, coroutine, looped = Point(), wait(), ValueError("loop")
    looped.args = ("loop", looped)
    try:
        assert printed(point) == f"<{__name__}.{local}.Point object>"
        assert printed(point.move) == (
            f"<bound method {local}.Point.move of <{__name__}.{local}.Point object>>"
        )
        assert printed(Point) == f"<class '{__name__}.{local}.Point'>"
        assert printed(int) == "<class 'int'>"
        assert printed(asyncio) == "<module 'asyncio'>"  # without the file it came from
        assert printed(ticks()) == f"<async_generator object {local}.ticks>"
        assert printed(coroutine) == f"<coroutine object {local}.wait>"
        line = wait.__code__.co_firstlineno
        assert printed(wait.__code__) == f"<code object wait, line {line}>"
        frame = printed(sys._getframe())
        assert frame.startswith("<frame, line ") and frame.endswith(f", code {local[:-9]}>")
        assert printed([].append) == "<built-in method append of list object>"
        assert printed(len) == "<built-in function len>"
        assert printed(range(3)) == "range(0, 3)"
        assert printed({"a": 1}.keys()) == "dict_keys(['a'])"
        assert printed({}.values()) == "dict_values([])"
        assert printed(KeyError("k")) == "KeyError('k')"
        assert printed(looped) == "ValueError('loop', ValueError(...))"
    finally:
        coroutine.close()


def test_an_exception_keeps_its_message_when_python_prints_it_from_plain_values() -> None:
    called: list[str] = []

    class Shown:
        def __repr__(self) -> str:
            called.append("repr")
            return "shown"

        def __str__(self) -> str:
            called.append("str")
            return "shown"

    class Place:  # a path-like object, as open() keeps in the error it raises
        def __fspath__(self) -> str:
            return "missing.txt"

        def __repr__(self) -> str:
            called.append("repr")
            return "place"

    class Plain(Exception):
        pass

    class Oops(Exception):
        def __str__(self) -> str:
            called.append("str")
            return "oops"

    shown = f"<{__name__}.{Shown.__qualname__} object>"
    missing = "No such file or directory"
    cases: list[tuple[BaseException, str]] = [
        (ValueError("bad", 3), "ValueError: ('bad', 3)"),
        (KeyError("k"), "KeyError: 'k'"),
        (Plain("fine"), "Plain: fine"),
        (StopIteration(), "StopIteration"),
        (
            SyntaxError("invalid", ("x.py", 1, 2, "x = (", 1, 3)),
            "SyntaxError: invalid (x.py, line 1)",
        ),
        (
            FileNotFoundError(2, missing, "a.txt"),
            f"FileNotFoundError: [Errno 2] {missing}: 'a.txt'",
        ),
        (Oops("x", 3), "Oops('x', 3)"),  # its own __str__ would run the program's code
        (Oops(), "Oops()"),
        (ValueError(Shown()), f"ValueError({shown})"),
        (ValueError([1, 2]), "ValueError([1, 2])"),
        (ValueError(10**5000), "ValueError(<int with 5,001 digits>)"),
        (FileNotFoundError(2, missing, Place()), f"FileNotFoundError(2, '{missing}')"),
    ]
    for error, text in cases:
        assert described(error) == text
    assert called == []


def test_format_2_labels_values_briefly_and_queues_nothing() -> None:
    """A label (SPEC.md §5b.7) is a scalar, a string cut at 60 characters, a small tuple or
    frozenset printed, or a reference, printed too for a small list, dict or set and for a
    class, function or module. Labelling gives an object its id, but the next heap() doesn't
    show it."""
    serializer = Serializer(v2=True)
    pair, items = [1, 2], ["a" * 40, "b"]
    values: list[object] = [
        None,
        True,
        2.5,
        math.inf,
        7,
        2**60,
        "short",
        "x" * 70,
        (1, "a"),
        frozenset({2}),
        (1, 2, 3, 4, 5),
        pair,
        {"k": b"v"},
        items,
        [[1]],
        len,
        int,
        math,
        Box(1),
        pair,
    ]
    assert [serializer.label(value) for value in values] == [
        None,
        True,
        2.5,
        {"inf": 1},
        7,
        {"cls": 0, "p": "1152921504606846976"},  # past 2**53, so tagged with its class
        "short",
        "x" * 60 + "…",
        {"cls": 1, "p": "(1, 'a')"},
        {"cls": 2, "p": "frozenset({2})"},
        {"ref": 1},  # more items than a label prints
        {"ref": 2, "p": "[1, 2]"},
        {"ref": 3, "p": "{'k': b'v'}"},
        {"ref": 4, "p": "['" + "a" * 38 + "…"},  # printed forms are cut at 40 characters
        {"ref": 5},  # it holds a list, not only scalars
        {"ref": 6, "p": "<built-in function len>"},
        {"ref": 7, "p": "<class 'int'>"},
        {"ref": 8, "p": "<module 'math'>"},
        {"ref": 9},
        {"ref": 2, "p": "[1, 2]"},
    ]
    assert serializer.heap() == {}
    assert [row[1] for row in serializer.classes] == [
        "int",
        "tuple",
        "frozenset",
        "list",
        "dict",
        "builtin_function_or_method",
        "type",
        "module",
        "Box",
    ]
    assert serializer.objs == [1, 3, 4, 3, 3, 5, 6, 7, 8]
    assert serializer.value(pair) == {"ref": 2}
    assert serializer.heap()[2]["c"] == 3


def test_format_2_objects_carry_their_class_as_a_row_of_classes() -> None:
    """An object's row in objs is the class it had when first seen, and a heap object's c is
    its class now. Classes are told apart by identity, and one whose name isn't the end of
    its qualname keeps its name too."""

    def made() -> type:
        class Twin:
            pass

        return Twin

    class Renamed:
        pass

    Renamed.__name__ = "Other"
    box = Box([1])
    serializer = Serializer(v2=True)
    for thing in (box, made()(), made()(), Renamed(), len):
        serializer.value(thing)
    heap = serializer.heap()
    local = f"{test_format_2_objects_carry_their_class_as_a_row_of_classes.__name__}.<locals>"
    assert serializer.classes == [
        [__name__, "Box"],
        [__name__, f"{local}.made.<locals>.Twin"],
        [__name__, f"{local}.made.<locals>.Twin"],
        [__name__, f"{local}.Renamed", "Other"],
        ["builtins", "builtin_function_or_method"],
        ["builtins", "list"],
    ]
    assert serializer.objs == [0, 1, 2, 3, 4, 5]
    assert [heap[oid]["c"] for oid in range(1, 7)] == [0, 1, 2, 3, 4, 5]
    assert heap[5]["t"] == "repr"
    box.__class__ = Guarded
    serializer.value(box)
    assert serializer.heap()[1]["c"] == 6 and serializer.classes[6] == [__name__, "Guarded"]
    assert serializer.objs[0] == 0
    _, old = snapshot(Box(1))
    assert "c" not in old[1]


def test_format_2_keeps_an_exceptions_message_or_else_prints_its_arguments() -> None:
    called: list[str] = []

    class Shown:
        def __repr__(self) -> str:
            called.append("repr")
            return "shown"

    class Oops(Exception):
        def __str__(self) -> str:
            called.append("str")
            return "oops"

    shown = f"<{__name__}.{Shown.__qualname__} object>"
    cases: list[tuple[BaseException, tuple[str, bool]]] = [
        (ValueError("bad", 3), ("('bad', 3)", False)),
        (KeyError("k"), ("'k'", False)),
        (StopIteration(), ("", False)),
        (ValueError(f"made {object()!r}"), ("made <object object>", False)),
        (ValueError("x" * 300), ("x" * MAX_REPR + "…", False)),
        (Oops("x", 3), ("Oops('x', 3)", True)),  # its own __str__ would run the program's code
        (ValueError(Shown()), (f"ValueError({shown})", True)),
    ]
    for error, expected in cases:
        assert exception_text(error) == expected
    assert called == []
