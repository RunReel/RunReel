"""Format 2's calls table, with what readers work out from it (SPEC.md §5b.4).

Rows are activations of project code in the order they began, which is pre-order: a call's
subtree is the run of later rows that are deeper than it. From the columns this works out each
call's first step, parent, subtree end and frame id, and which call was running at each step,
and check() tests the table against the invariants every decoder relies on.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import accumulate
from typing import Any

from runreel.trace.model import Calls

_COLUMNS = ("f", "d", "fr", "ln", "s", "n", "a", "o", "r")


class CallTable:
    """A format 2 trace's calls table, column by column, plus:

    - start: the steps recorded when each call began (s, no longer delta-coded);
    - parent: the row of each call's parent, -1 for a root;
    - end: the row after each call's subtree;
    - fid: each call's frame id, the one its steps' stacks use.
    """

    def __init__(self, calls: Calls) -> None:
        columns: dict[str, Any] = dict(calls)
        self.lengths = {name: len(columns.get(name, [])) for name in _COLUMNS}
        self.f, self.d, self.fr, self.ln = calls["f"], calls["d"], calls["fr"], calls["ln"]
        self.n, self.a, self.o, self.r = calls["n"], calls["a"], calls["o"], calls["r"]
        self.w: dict[str, list[Any]] = calls.get("w", {})
        self.start = list(accumulate(calls["s"]))
        size = len(self.f)
        self.parent = [-1] * size
        self.end = [size] * size
        self.fid = [row + 1 for row in range(size)]
        open_rows: list[int] = []  # the chain of calls the current row is inside
        for row in range(min(size, len(self.d), len(self.fr))):
            while len(open_rows) > max(self.d[row], 0):
                self.end[open_rows.pop()] = row
            if open_rows:
                self.parent[row] = open_rows[-1]
            open_rows.append(row)
            back = self.fr[row]
            if 0 < back <= row:
                self.fid[row] = self.fid[row - back]

    def __len__(self) -> int:
        return len(self.f)

    def chain(self, row: int) -> list[int]:
        """The rows from the root down to row."""
        rows: list[int] = []
        while row >= 0:
            rows.append(row)
            row = self.parent[row]
        return rows[::-1]

    def running(self, steps: int) -> list[int]:
        """The row running at each of the first `steps` steps: the deepest call whose steps
        include it, or -1 where none does."""
        rows = [-1] * steps
        for row in range(len(self)):  # pre-order, so a deeper call overwrites the calls around it
            first = min(self.start[row], steps)
            last = min(first + max(self.n[row], 0), steps)
            rows[first:last] = [row] * (last - first)
        return rows

    def check(
        self,
        *,
        steps: int | None = None,
        stacks: Sequence[Sequence[int]] | None = None,
        exceptions: int | None = None,
        params: Sequence[int] | None = None,
    ) -> list[str]:
        """What's wrong with the table, one problem a line; nothing if it's sound.

        steps is how many steps the trace has, stacks the frame ids on each step's stack,
        exceptions how many rows the exceptions table has, and params how many parameters each
        function in fns takes. Each is checked only if given.
        """
        size = len(self)
        if any(length != size for length in self.lengths.values()):
            return [f"the columns' lengths differ: {self.lengths}"]
        problems: list[str] = []
        last_child: dict[int, int] = {}  # parent row (-1 for the roots) -> its latest child
        for row in range(size):
            problems += self._row(row, exceptions, params)
            parent, begun, ends = self.parent[row], self.start[row], self.start[row] + self.n[row]
            if row and begun < self.start[row - 1]:
                problems.append(f"row {row} began at step {begun}, before row {row - 1} did")
            if parent >= 0 and not (
                self.start[parent] <= begun and ends <= self.start[parent] + self.n[parent]
            ):
                problems.append(f"row {row}'s steps aren't inside its parent's, row {parent}'s")
            sibling = last_child.get(parent)
            if sibling is not None and begun < self.start[sibling] + self.n[sibling]:
                problems.append(f"row {row} began before row {sibling}, the call before it, ended")
            last_child[parent] = row
            if steps is not None and ends > steps:
                problems.append(f"row {row}'s steps run past the trace's {steps}")
        for key in self.w:
            if not (key.isdigit() and int(key) < size):
                problems.append(f"writes for row {key}, which isn't a row")
        if stacks is not None:
            running = self.running(len(stacks))
            for at, stack in enumerate(stacks):
                row = running[at]
                expected = [self.fid[r] for r in self.chain(row)] if row >= 0 else []
                if list(stack) != expected:
                    problems.append(
                        f"step {at}'s stack is {list(stack)}, but its call chain gives {expected}"
                    )
        return problems

    def _row(self, row: int, exceptions: int | None, params: Sequence[int] | None) -> list[str]:
        """What's wrong with one row on its own, and with how it follows the row before."""
        problems: list[str] = []
        depth, back, outcome, result = self.d[row], self.fr[row], self.o[row], self.r[row]
        if row == 0 and depth != 0:
            problems.append(f"row 0 has depth {depth}, not 0")
        elif row and not 0 <= depth <= self.d[row - 1] + 1:
            problems.append(f"row {row} has depth {depth} after row {row - 1}'s {self.d[row - 1]}")
        if depth == 0 and self.ln[row] != 0:
            problems.append(f"row {row} is a root but has call-site line {self.ln[row]}")
        if self.n[row] < 0:
            problems.append(f"row {row} has a negative step count")
        if back > 0:
            first = row - back
            if first < 0 or self.f[first] != self.f[row] or self.fr[first] > 0:
                problems.append(f"row {row} resumes row {first}, which didn't start its frame")
            elif self._before(row) not in (1, 3):
                problems.append(f"row {row} resumes a frame that hadn't yielded")
        elif back < -1:
            problems.append(f"row {row} has fr {back}")
        if back and self.a[row]:
            problems.append(f"row {row} resumes a frame but has arguments")
        elif not back and params is not None:
            fn = self.f[row]
            if 0 <= fn < len(params) and len(self.a[row]) != params[fn]:
                problems.append(f"row {row} has {len(self.a[row])} arguments, not {params[fn]}")
        if outcome not in (0, 1, 2, 3):
            problems.append(f"row {row} has outcome {outcome}")
        elif outcome == 2 and not (  # -1: the exceptions table was full
            type(result) is int and result >= -1 and (exceptions is None or result < exceptions)
        ):
            problems.append(f"row {row} left because of an exception, but r is {result!r}")
        elif outcome == 3 and result is not None:
            problems.append(f"row {row}'s end wasn't seen, but r is {result!r}")
        return problems

    def _before(self, row: int) -> int | None:
        """The outcome of the activation of row's frame just before row, if there is one."""
        for earlier in range(row - 1, -1, -1):
            if self.fid[earlier] == self.fid[row]:
                return self.o[earlier]
        return None
