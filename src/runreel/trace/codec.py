"""Encode a run's states as keyframes plus deltas, and rebuild the state at any step.

A keyframe is a delta from the empty state, so one function, _apply, decodes both, in either
trace format. A changed object is sent as a patch when that is shorter than sending the whole
object again.

Format 1 steps come from encode(). Format 2 steps (SPEC.md §5b.6) come from an Encoder, which
dumps each step to JSON as it's made, so a long run keeps only text and keyframes can be placed
by their exact size. They differ from format 1's in what they leave to the trace's tables: a
frame sends f, its index in fns, instead of fn, and an object leaves out cls, sending c only
when its class isn't the one objs gives. Names fills both back in. They also send stack changes
as st, [keep, *push], and add how and x.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import chain, compress, count, repeat
from operator import is_not, itemgetter
from typing import Any, cast

from runreel.trace.model import (
    SCHEMA_VERSIONS,
    Frame,
    FramePatch,
    HeapObject,
    ObjectPatch,
    State,
    Step,
    Trace,
    TraceV2,
    Value,
)

KEY_EVERY = 100
MIN_GAP = 100  # format 2: steps from one keyframe to the next, at least
MAX_GAP = 300  # and at most
MAX_EDITS = 16  # a list diff stops looking past this many removed plus inserted items
SMALL_STRETCH = 8  # a changed stretch this short is sent as one splice, without a diff
_FID = itemgetter("fid")


def encode(states: Iterable[State], *, key_every: int = KEY_EVERY) -> list[Step]:
    """Turn full states into format 1 steps: a keyframe every `key_every` steps, deltas in
    between.

    The states must not be changed afterwards, because the steps share their objects.
    """
    if key_every < 1:
        raise ValueError("key_every must be at least 1")
    steps: list[Step] = []
    prev = _empty_state()
    for i, cur in enumerate(states):
        key = i % key_every == 0
        steps.append(_diff(_empty_state() if key else prev, cur, key=key))
        prev = cur
    return steps


class Encoder:
    """Turns a run's states into format 2 steps, one state at a time, each dumped to JSON as
    soon as it's made.

    Step 0 is a keyframe, and so is any step at least min_gap steps after the last one, once
    the steps since it add up to twice its size, and in any case the step max_gap after it.

    objs is the trace's objs table, which the caller keeps filling as objects get ids: an
    object whose class isn't the one objs gives, or that isn't in it yet, is sent with c.
    States carry each frame's f and each object's c; the encoder leaves out fn and cls.
    """

    def __init__(
        self, objs: Sequence[int], *, min_gap: int = MIN_GAP, max_gap: int = MAX_GAP
    ) -> None:
        if not 1 <= min_gap <= max_gap:
            raise ValueError("min_gap must be at least 1 and no more than max_gap")
        self.objs, self.min_gap, self.max_gap = objs, min_gap, max_gap
        self.keys: list[int] = []  # the keyframes' step indexes
        self.size = 2  # bytes of the steps as json() writes them
        self._texts: list[str] = []
        self._prev = _empty_state()
        self._key_size = 0  # bytes of the last keyframe
        self._since = 0  # bytes of the steps after it

    def add(self, state: State) -> None:
        """Encode the next state. Don't change it afterwards: the next step is a delta from it,
        and shares its objects."""
        if "exc" in state:
            raise ValueError("format 2 gives an exception as x, its index in exceptions")
        at = len(self._texts)
        gap = at - self.keys[-1] if self.keys else 0
        key = (
            not at
            or gap >= self.max_gap
            or (gap >= self.min_gap and self._since >= 2 * self._key_size)
        )
        step = _diff(_empty_state() if key else self._prev, state, key=key, objs=self.objs)
        text = _dump(step)
        size = len(text.encode())
        if key:
            self.keys.append(at)
            self._key_size, self._since = size, 0
        else:
            self._since += size
        self.size += size + (1 if at else 0)
        self._texts.append(text)
        self._prev = state

    def __len__(self) -> int:
        return len(self._texts)

    def json(self) -> str:
        """The steps so far, as a JSON array."""
        return "[" + ",".join(self._texts) + "]"

    def steps(self) -> list[Step]:
        """The steps so far, read back from their JSON."""
        return cast(list[Step], json.loads(self.json()))


class Names:
    """What a format 2 trace's tables say about its steps: the name of each function, which
    format 1 sends as a frame's fn, and of each class, format 1's cls."""

    def __init__(self, trace: Mapping[str, Any]) -> None:
        self.fns: list[str] = [_last(fn[1]) for fn in trace["fns"]]
        self.classes: list[str] = [
            cls[2] if len(cls) > 2 else _last(cls[1]) for cls in trace["classes"]
        ]
        self.objs: list[int] = trace["objs"]

    def class_of(self, oid: int) -> int | None:
        """The class objs gives object oid, as an index in classes, if it gives one."""
        return self.objs[oid - 1] if 0 < oid <= len(self.objs) else None


def _last(qualname: str) -> str:
    """A function's or class's own name, the last part of its qualified name."""
    return qualname.rpartition(".")[2]


def check_version(trace: Mapping[str, Any]) -> int:
    """The trace's format, if it's one this RunReel reads; otherwise ValueError."""
    schema = trace.get("schema")
    if type(schema) is not int or schema not in SCHEMA_VERSIONS:
        formats = " and ".join(map(str, SCHEMA_VERSIONS))
        raise ValueError(f"this RunReel reads trace formats {formats}, not {schema!r}")
    return schema


def decode(trace: Mapping[str, Any]) -> Iterator[State]:
    """Yield the full state after each step of a format 1 or format 2 trace."""
    names = Names(trace) if check_version(trace) == 2 else None
    return iter_states(trace["steps"], names)


def iter_states(steps: Sequence[Step], names: Names | None = None) -> Iterator[State]:
    """Yield the full state after each step, in order. Format 2 steps need their trace's names
    to fill in fn and cls; without them those are left empty."""
    state = _empty_state()
    for i, step in enumerate(steps):
        if i == 0 and not step.get("key"):
            raise ValueError("the first step must be a keyframe")
        _apply(state, step, names)
        yield copy.deepcopy(state)


def state_at(steps: Sequence[Step], n: int, names: Names | None = None) -> State:
    """Rebuild the state after step n by replaying from the nearest keyframe at or before it."""
    if not 0 <= n < len(steps):
        raise IndexError(f"step {n} is out of range for {len(steps)} steps")
    k = n
    while not steps[k].get("key"):
        if k == 0:
            raise ValueError("the first step must be a keyframe")
        k -= 1
    state = _empty_state()
    for step in steps[k : n + 1]:
        _apply(state, step, names)
    return state


def dumps(trace: Trace | TraceV2 | Mapping[str, Any], steps: Encoder | None = None) -> str:
    """Serialise a trace as compact JSON. Raises on NaN or infinity, which must be tagged.

    With steps, an Encoder's steps are written in place of the trace's own.

    A lone surrogate in a string, half of an emoji say, can't be written as UTF-8, so it's
    written as a JSON escape (\\ud83d), which reads back as the same string.
    """
    if steps is None:
        return _dump(trace)
    parts = [
        f"{_dump(key)}:{steps.json() if key == 'steps' else _dump(value)}"
        for key, value in trace.items()
    ]
    if "steps" not in trace:
        parts.append(f'"steps":{steps.json()}')
    return "{" + ",".join(parts) + "}"


def _dump(data: object) -> str:
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return _SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


_SURROGATE = re.compile("[\ud800-\udfff]")


def _empty_state() -> State:
    return {"ev": "line", "line": 0, "stack": [], "heap": {}}


def _diff(prev: State, cur: State, *, key: bool, objs: Sequence[int] | None = None) -> Step:
    """The step that turns prev into cur: only the frames, locals and objects that changed.
    With objs, it's a format 2 step: see Encoder."""
    step: Step = {"ev": cur["ev"], "line": cur["line"]}
    if key:
        step["key"] = True
    old_stack, new_stack = prev["stack"], cur["stack"]
    fids = list(map(_FID, new_stack))
    old_fids = list(map(_FID, old_stack))
    if fids != old_fids:
        if objs is None or key:
            step["stack"] = fids
        else:
            keep = _matching(old_fids, fids)
            step["st"] = [keep, *fids[keep:]]
    old_frames = dict(zip(old_fids, old_stack, strict=True))
    top = len(new_stack) - 1
    # A frame that is the very one sent last step hasn't changed, since the tracer sends a frame
    # that hasn't run again as it was, so only the others are compared, and the running one.
    renewed = set(compress(count(), map(is_not, new_stack, chain(old_stack, repeat(None)))))
    frames: dict[str, FramePatch] = {}
    for depth in sorted(renewed | {top}) if new_stack else []:
        frame = new_stack[depth]
        top_line = cur["line"] if depth == top else None
        patch = _frame_patch(old_frames.get(frame["fid"]), frame, top_line, objs is not None)
        if patch:
            frames[str(frame["fid"])] = patch
    if frames:
        step["frames"] = frames
    before, after = prev["heap"], cur["heap"]
    if after is not before:  # the tracer hands back the same heap when nothing in it changed
        # Unchanged objects are the very objects sent before, so they're skipped at C speed.
        changed = compress(after, map(is_not, after.values(), map(before.get, after)))
        heap: dict[str, HeapObject | ObjectPatch] = {}
        for oid in sorted(changed):
            obj, old = after[oid], before.get(oid)
            whole = obj if objs is None else _wire(obj, oid, objs)
            entry = whole if old is None else _heap_entry(old, obj, whole)
            if entry is not None:
                heap[str(oid)] = entry
        if heap:
            step["heap"] = heap
        gone = sorted(before.keys() - after.keys())
        if gone:
            step["gc"] = gone
    if "ret" in cur:
        step["ret"] = cur["ret"]
    if "exc" in cur:
        step["exc"] = cur["exc"]
    if "how" in cur:
        step["how"] = cur["how"]
    if "x" in cur:
        step["x"] = cur["x"]
    return step


def _wire(obj: HeapObject, oid: int, objs: Sequence[int]) -> HeapObject:
    """obj as a format 2 step sends it whole: without cls, and with c only if objs doesn't
    give its class."""
    sent = cast(HeapObject, {k: v for k, v in obj.items() if k not in ("cls", "c")})
    if not (0 < oid <= len(objs) and objs[oid - 1] == obj["c"]):
        sent["c"] = obj["c"]
    return sent


def _frame_patch(old: Frame | None, new: Frame, top_line: int | None, v2: bool) -> FramePatch:
    """What changed in one frame. A line is sent only if the decoder couldn't infer it."""
    patch: FramePatch = {}
    if old is None:
        if v2:
            patch["f"] = new["f"]
        else:
            patch["fn"] = new["fn"]
    inferred = top_line if top_line is not None else old["line"] if old else None
    if new["line"] != inferred:
        patch["line"] = new["line"]
    changed, removed = _changes(old["locals"] if old else {}, new["locals"])
    if changed:
        patch["set"] = changed
    if removed:
        patch["del"] = removed
    return patch


def _heap_entry(
    old: HeapObject, new: HeapObject, whole: HeapObject
) -> HeapObject | ObjectPatch | None:
    """What to send for an object that already existed: nothing if it hasn't changed, else a
    patch if that is shorter than whole, the object as it would be sent, else whole."""
    if old is new:  # a tracer that reuses unchanged objects makes this the common case
        return None
    kind = (new["t"], new.get("cls"), new.get("c"))
    if new["t"] == "repr" or (old["t"], old.get("cls"), old.get("c")) != kind:
        return None if _same(old, new) else whole
    patch: ObjectPatch = {}
    if new["t"] == "obj":
        changed, removed = _changes(old["fields"], new["fields"])
        if changed:
            patch["set"] = changed
        if removed:
            patch["del"] = removed
        count = len(new["fields"])
    else:
        ops = _item_ops(old["items"], new["items"])
        if ops:
            patch["ops"] = ops
        if old.get("more", 0) != new.get("more", 0):
            patch["more"] = new.get("more", 0)
        count = len(new["items"])
    if not patch:
        return None
    # Each item or field adds at least two bytes to the object (itself and a comma), so the
    # object is only sized exactly when that lower bound doesn't settle the choice.
    size = _size(patch)
    return patch if size < 2 * count or size < _size(whole) else whole


def _changes(old: dict[str, Value], new: dict[str, Value]) -> tuple[dict[str, Value], list[str]]:
    """The names in new that are new or changed, and the names in old that are gone."""
    changed = {k: v for k, v in new.items() if k not in old or not _same(old[k], v)}
    return changed, [k for k in old if k not in new]


def _item_ops(old: list[Any], new: list[Any]) -> list[list[Any]]:
    """Ops that turn the old items into the new: the fewest edits or one splice of the
    stretch that changed, whichever is shorter. Matching items at both ends are skipped."""
    lo = _matching(old, new)
    hi = _matching(old[lo:][::-1], new[lo:][::-1])
    a, b = old[lo : len(old) - hi], new[lo : len(new) - hi]
    if not a and not b:
        return []
    splice: list[list[Any]] = [[lo, b[0]]] if len(a) == len(b) == 1 else [[lo, len(a), b]]
    # Diffing a short stretch could save only a few bytes, so it isn't worth the time.
    runs = None if len(a) + len(b) <= SMALL_STRETCH else _myers(a, b)
    if runs is None or len(runs) == 1:  # a single run is the whole stretch, so it is the splice
        return splice
    ops: list[list[Any]] = [
        [lo + x0, b[y0]] if x1 - x0 == y1 - y0 == 1 else [lo + x0, x1 - x0, b[y0:y1]]
        for x0, x1, y0, y1 in runs
    ]
    # Each item in the splice costs at least two bytes, the same bound as in _heap_entry.
    size = _size(ops)
    return ops if size < 2 * len(b) or size < _size(splice) else splice


def _myers(a: list[Any], b: list[Any]) -> list[list[int]] | None:
    """Myers' diff: the fewest removals plus insertions that turn a into b, or None if that
    takes more than MAX_EDITS. Edits with no kept item between them form one run
    [x0, x1, y0, y1], which replaces a[x0:x1] with b[y0:y1].

    Picture a grid with a along the top and b down the side. A diagonal move keeps an item and
    is free; a move right removes an item and a move down inserts one. Diagonal k is where
    x - y == k. In round d, v[k] is how far right a path with d edits gets on diagonal k. The
    first round that reaches the bottom-right corner has the fewest edits, and the v saved
    from each round lead the path back.
    """
    n, m = len(a), len(b)
    if abs(n - m) > MAX_EDITS:
        return None
    v = {1: 0}
    rounds: list[dict[int, int]] = []
    for d in range(MAX_EDITS + 1):
        rounds.append(v.copy())
        for k in range(-d, d + 1, 2):
            # Extend whichever neighbour got further: down from k + 1 or right from k - 1.
            down = k == -d or (k != d and v[k - 1] < v[k + 1])
            x = v[k + 1] if down else v[k - 1] + 1
            y = x - k
            if x < n and y < m and _same(a[x], b[y]):  # most snakes are empty: check one first
                x += 1 + _matching(a[x + 1 :], b[y + 1 :])
                y = x - k
            v[k] = x
            if x >= n and y >= m:
                return _runs(rounds, n, m)
    return None


def _runs(rounds: list[dict[int, int]], n: int, m: int) -> list[list[int]]:
    """Walk Myers' path back from the corner, joining edits that have no kept item between."""
    runs: list[list[int]] = []
    x, y = n, m
    for d in range(len(rounds) - 1, 0, -1):
        v, k = rounds[d], x - y
        down = k == -d or (k != d and v[k - 1] < v[k + 1])
        px = v[k + 1] if down else v[k - 1]
        py = px - (k + 1 if down else k - 1)
        ex, ey = (px, py + 1) if down else (px + 1, py)  # where this edit ends
        if runs and runs[-1][0] == ex and runs[-1][2] == ey:
            runs[-1][0], runs[-1][2] = px, py
        else:
            runs.append([px, ex, py, ey])
        x, y = px, py
    return runs[::-1]


def _matching(xs: Sequence[Any], ys: Sequence[Any]) -> int:
    """How many items match at the start of xs and ys. Pairs that are the same object are
    skipped in C; only the others are compared with _same, one at a time."""
    for i in compress(count(), map(is_not, xs, ys)):
        if not _same(xs[i], ys[i]):
            return i
    return min(len(xs), len(ys))


def _size(data: object) -> int:
    """Bytes of data's JSON as dumps writes it."""
    return len(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode())


def _apply(state: State, step: Step, names: Names | None = None) -> None:
    """Apply one step of either format to state in place. A keyframe first resets the state
    to empty. A format 2 step's frames and objects get their names from names, if given."""
    if step.get("key"):
        state["stack"], state["heap"] = [], {}
    state["ev"], state["line"] = step["ev"], step["line"]
    state.pop("ret", None)
    state.pop("exc", None)
    state.pop("how", None)
    state.pop("x", None)
    fids: list[int] | None = None
    if "stack" in step:
        fids = step["stack"]
    elif "st" in step:
        keep, *push = step["st"]
        fids = [frame["fid"] for frame in state["stack"][:keep]] + push
    if fids is not None:
        by_fid = {frame["fid"]: frame for frame in state["stack"]}
        state["stack"] = [
            by_fid.get(fid) or {"fid": fid, "fn": "", "line": 0, "locals": {}} for fid in fids
        ]
    if state["stack"]:
        state["stack"][-1]["line"] = step["line"]
    by_fid = {frame["fid"]: frame for frame in state["stack"]}
    for fid, patch in step.get("frames", {}).items():
        frame = by_fid[int(fid)]
        if "fn" in patch:
            frame["fn"] = patch["fn"]
        if "f" in patch:
            frame["f"] = patch["f"]
            frame["fn"] = names.fns[patch["f"]] if names else ""
        if "line" in patch:
            frame["line"] = patch["line"]
        frame["locals"].update(patch.get("set", {}))
        for name in patch.get("del", []):
            del frame["locals"][name]
    for oid, entry in step.get("heap", {}).items():
        if "t" in entry:
            obj = _copy_object(cast(HeapObject, entry))
            if "cls" not in obj:  # format 2: the class comes from the tables
                c = obj["c"] if "c" in obj else names.class_of(int(oid)) if names else None
                if c is not None:
                    obj["c"] = c
                obj["cls"] = names.classes[c] if names and c is not None else ""
            state["heap"][int(oid)] = obj
        else:
            _apply_patch(state["heap"][int(oid)], entry)
    for gone in step.get("gc", []):
        del state["heap"][gone]
    if "ret" in step:
        state["ret"] = step["ret"]
    if "exc" in step:
        state["exc"] = step["exc"]
    if "how" in step:
        state["how"] = step["how"]
    if "x" in step:
        state["x"] = step["x"]


def _apply_patch(obj: HeapObject, patch: ObjectPatch) -> None:
    """Edit an object in place. Ops index the items as they were, so they run back to front."""
    for op in reversed(patch.get("ops", [])):
        if len(op) == 2:
            obj["items"][op[0]] = op[1]
        else:
            start, count, items = op
            obj["items"][start : start + count] = items
    if "set" in patch:
        obj["fields"].update(patch["set"])
    for name in patch.get("del", []):
        del obj["fields"][name]
    if "more" in patch:
        if patch["more"]:
            obj["more"] = patch["more"]
        else:
            obj.pop("more", None)


def _copy_object(obj: HeapObject) -> HeapObject:
    """A copy whose items or fields can be patched without changing the trace itself."""
    copied = obj.copy()
    if "items" in obj:
        copied["items"] = list(obj["items"])
    if "fields" in obj:
        copied["fields"] = dict(obj["fields"])
    return copied


def _same(a: object, b: object) -> bool:
    """Equality that tells 1, 1.0 and True apart (Python's == doesn't) and keeps 0.0's sign."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(v, b[k]) for k, v in a.items())
    if isinstance(a, float) and isinstance(b, float):
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    return a == b
