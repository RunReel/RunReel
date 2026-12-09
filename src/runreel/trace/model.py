"""Trace formats 1 and 2: the JSON shapes shared by the tracer, the codec and the player.

A value is a JSON scalar or one of five tagged objects: {"ref": id} points to a heap
object, and {"inf": 1 | -1}, {"nan": 1} and {"bigint": "digits"} carry numbers that
JSON can't hold. {"float": "1.0"} carries a float as Python prints it, when a JSON reader
would print it differently (1.0 as 1, -0.0 as 0, 1e-05 as 0.00001). The formal definition
is schema/trace-v1.schema.json.

Format 2 (SPEC.md §5b) keeps format 1's steps, for the code whose lines are recorded, and adds
tables beside them: a row for every call of project code, a row for every exception that
reaches it, and the files, functions and classes those name. Its steps send a frame's function
and an object's class as indexes into those tables, and a decoder that has them fills in
format 1's names. Format 2 adds the values {"masked": n}, a secret left out, and, in labels
only, {"cls": k} for an object whose identity isn't tracked, and "p", a short printed form,
beside a "ref". Its formal definition is schema/trace-v2.schema.json.
"""

from __future__ import annotations

from enum import IntFlag
from typing import Any, Literal, TypedDict

SCHEMA_VERSION = 1  # the format the tracer writes
SCHEMA_VERSIONS = (1, 2)  # the formats the codec reads

Event = Literal["call", "line", "return", "exception"]
How = Literal["resume", "yield", "unwind"]  # format 2: a call or return that isn't plain

Value = None | bool | int | float | str | dict[str, Any]


class _FrameBase(TypedDict):
    fid: int
    fn: str
    line: int
    locals: dict[str, Value]


class Frame(_FrameBase, total=False):
    """One call on the stack: its id, function name, current line and local variables. In
    format 2, f is its function's index in fns, and decoding fills in fn from it."""

    f: int


class _HeapObjectBase(TypedDict):
    t: Literal["seq", "map", "obj", "repr"]


class HeapObject(_HeapObjectBase, total=False):
    """An object that variables refer to. Which keys are present depends on t.

    cls is its class's name. Format 2 steps leave it out, since objs gives every object's class
    as an index in classes; they send c, a class index, only for an object whose class isn't the
    one objs gives. Decoding a format 2 step fills in both c and cls."""

    cls: str
    c: int
    items: list[Any]  # seq: values; map: [key, value] pairs
    more: int  # number of items left out beyond the size cap (absent when 0)
    fields: dict[str, Value]  # obj only
    v: str  # repr only


# "del" is a Python keyword, so the two patch types use the functional syntax.

# Changes to an object that keeps its t and cls. ops edit a seq's or map's items: [i, item]
# replaces one item, and [start, count, items] removes count items at start and inserts items
# there. Indices are the old ones, so ops are applied back to front. set and del edit an obj's
# fields, and more replaces the count of items left out (0 removes it).
ObjectPatch = TypedDict(
    "ObjectPatch",
    {"ops": list[list[Any]], "set": dict[str, Value], "del": list[str], "more": int},
    total=False,
)

# fn is format 1's function name and f format 2's index in fns, sent when the frame first
# appears on the stack.
FramePatch = TypedDict(
    "FramePatch",
    {"fn": str, "f": int, "line": int, "set": dict[str, Value], "del": list[str]},
    total=False,
)


class _StepBase(TypedDict):
    ev: Event
    line: int


class Step(_StepBase, total=False):
    """What one step changed. A keyframe (key=True) is a delta from the empty state.

    Format 2 steps send st, [keep, *push], instead of stack on deltas: keep the first keep frame
    ids, then push these. They add how, and send x, an index in exceptions, instead of exc."""

    key: Literal[True]
    stack: list[int]
    st: list[int]
    frames: dict[str, FramePatch]
    heap: dict[str, HeapObject | ObjectPatch]
    gc: list[int]
    ret: Value
    exc: str
    how: How
    x: int


class _StateBase(TypedDict):
    ev: Event
    line: int
    stack: list[Frame]
    heap: dict[int, HeapObject]


class State(_StateBase, total=False):
    """The full program state after one step, as the tracer records it. Format 1 gives an
    exception as exc, its text; format 2 as x, its index in exceptions, and adds how."""

    ret: Value
    exc: str
    how: How
    x: int


class Source(TypedDict):
    file: str
    text: str
    entry: str


class _TraceBase(TypedDict):
    schema: Literal[1]
    language: Literal["python"]
    source: Source
    steps: list[Step]


class Trace(_TraceBase, total=False):
    """A whole run in format 1: the source, the steps, and what the run returned or printed."""

    result: Value
    error: str
    stdout: list[list[Any]]  # [step index, text]
    truncated: Literal[True]
    stopped: Literal["timeout", "interrupt"]  # the time limit ran out, or Ctrl+C


class FnFlag(IntFlag):
    """The flags of a format 2 function, the last item of its row in fns."""

    GENERATOR = 1
    COROUTINE = 2
    ASYNC_GENERATOR = 4
    CLASS_BODY = 8
    MODULE_BODY = 16
    LAMBDA = 32
    COMPREHENSION = 64  # or a generator expression
    FOCUSED = 128  # its lines are recorded
    QUALNAME_DERIVED = 256  # on Python 3.10, a qualname that couldn't be worked out: co_name


class ExceptionFlag(IntFlag):
    """The flags of a format 2 exception, in exceptions' fl column."""

    INTERNAL = 1  # a StopIteration or StopAsyncIteration that ends a loop or an await
    AT_CALL = 2  # first seen at a call into code that isn't recorded
    THROWN_IN = 4  # by a generator's throw() or close()
    TEXT_FROM_ARGS = 8  # its text was built from its arguments
    STOPPED_OUTSIDE = 16  # stopped by unrecorded code or the interpreter, not a handler


class _RunBase(TypedDict):
    how: Literal["script", "call", "module", "test"]
    entry: str  # call: the expression; module: "pkg.mod"; test: the node id; script: ""
    file: int  # the entry file, as an index in files
    focus: list[str]  # the focus in effect, defaults written out


class Run(_RunBase, total=False):
    """How a format 2 run was started, and which code had its lines recorded."""

    lines: list[list[int]]  # --lines ranges as [file, from, to]


class _FileBase(TypedDict):
    path: str  # relative to the project root, with / separators; never absolute


class File(_FileBase, total=False):
    """A file of project code: its whole text if any of its code is focused, else the spans
    of the functions that ran, as [first line, text]."""

    text: str
    tries: list[list[list[int]]]  # per try: its except clauses as [header, first, last, trivial]
    parts: list[list[Any]]


class _CallsBase(TypedDict):
    f: list[int]  # the function, as an index in fns
    d: list[int]  # depth, 0 for a root; the parent is the nearest earlier row one less deep
    fr: list[int]  # 0 a new frame; k > 0 resumes the frame first activated k rows earlier;
    # -1 resumes a frame begun before recording
    ln: list[int]  # the parent's line when the call began; 0 for a root
    s: list[int]  # steps recorded when the call began, delta-coded: s[0] is absolute
    n: list[int]  # steps recorded while it ran, its callees' included; 0 without lines
    a: list[list[Value]]  # a label for each parameter; [] for a resumption
    o: list[int]  # 0 returned, 1 yielded, 2 left because of an exception, 3 end not seen
    r: list[Value]  # o 0 or 1: the value's label; o 2: the exception's index; o 3: None


class Calls(_CallsBase, total=False):
    """Format 2's calls table: a row for every activation of project code, in the order they
    began, as columns of equal length."""

    w: dict[str, list[Any]]  # what a call without lines changed in objects passed to it


class Exceptions(TypedDict):
    """Format 2's exceptions table: a row for every exception that reaches project code, in
    the order they were first seen, as columns of equal length."""

    cls: list[int]  # its class, as an index in classes
    text: list[str]  # its message, built without running the program's code
    c: list[int]  # the call row where it was first seen
    ln: list[int]  # and the line
    fate: list[int]  # 0 stopped in row by, 1 left the outermost call, 2 still in flight
    by: list[int]  # the row where it stopped, for fate 0; otherwise -1
    ctx: list[int]  # the exception being handled when it was raised, or -1
    fl: list[int]  # ExceptionFlag


class _LimitsBase(TypedDict):
    steps: int
    calls: int
    objects: int


class Limits(_LimitsBase, total=False):
    over: dict[str, int]  # how many exceptions or labels went past their caps


class _ErrorBase(TypedDict):
    text: str


class Error(_ErrorBase, total=False):
    x: int  # the exception's index in exceptions; -1 if it never reached project code


class _TraceV2Base(TypedDict):
    schema: Literal[2]
    language: Literal["python"]
    python: str  # the Python version it ran on: call trees differ before 3.12
    run: Run
    files: list[File]
    fns: list[list[Any]]  # [file, qualname, line, params, flags]
    classes: list[list[str]]  # [module, qualname], or [module, qualname, name]
    objs: list[int]  # objs[oid - 1] is object oid's class, as an index in classes
    calls: Calls
    exceptions: Exceptions
    steps: list[Step]
    limits: Limits


class TraceV2(_TraceV2Base, total=False):
    """A whole run in format 2: SPEC.md §5b."""

    masks: list[dict[str, str]]
    resynced: int
    result: Value
    error: Error
    stdout: list[list[Any]]  # [last step before the write or -1, text, running call or -1]
    truncated: Literal["steps", "lines", "calls", "size"]
    stopped: Literal["timeout", "interrupt"]
