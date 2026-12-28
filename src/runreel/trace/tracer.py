"""Record a run of a Python file as a trace: one state per call, line, return or exception.

Only code from the user's file is traced. Library and built-in calls aren't stepped through,
but their effects show up in the next state. A "line" state is taken just before that line
runs. The events come from sys.monitoring on Python 3.12+ and sys.settrace before (events.py),
and deadline.py stops a program that runs too long.
"""

from __future__ import annotations

import codecs
import contextlib
import inspect
import io
import os
import platform
import sys
import tempfile
import threading
import types
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import Path
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from runreel.trace.codec import Encoder, encode
from runreel.trace.deadline import Deadline, TimeUp
from runreel.trace.events import Backend, open_source
from runreel.trace.focus import Focus
from runreel.trace.model import (
    Calls,
    Error,
    Event,
    ExceptionFlag,
    Exceptions,
    Frame,
    How,
    Run,
    State,
    Trace,
    TraceV2,
    Value,
)
from runreel.trace.opcodes import Instructions
from runreel.trace.serialize import Serializer, described, exception_text, printed
from runreel.trace.tables import Fns, tries

if TYPE_CHECKING:
    from _typeshed import ReadableBuffer

MAX_STEPS = 5000
MAX_CALLS = 50_000  # format 2: calls recorded, at most
MAX_EXCEPTIONS = 10_000  # format 2: rows in exceptions; the rest are counted
MAX_ERROR = 2000  # format 2: characters kept of the error's text
TIMEOUT = 60.0  # seconds
MAX_OUTPUT = 1_000_000  # characters of printed text kept
_RESUMABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_HIDDEN_AT_TOP_LEVEL = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, type)
_EXIT_CODE: Any = SystemExit.__dict__["code"]  # read as stored, without the program's code


@overload
def record(
    path: str | Path,
    call: str | None = None,
    *,
    lines: Collection[int] | None = None,
    max_steps: int = MAX_STEPS,
    args: Sequence[str] = (),
    stdin: str = "",
    backend: Backend = "auto",
    timeout: float | None = TIMEOUT,
    schema: Literal[2] = 2,
    focus: Sequence[str] | None = None,
) -> TraceV2: ...


@overload
def record(
    path: str | Path,
    call: str | None = None,
    *,
    lines: Collection[int] | None = None,
    max_steps: int = MAX_STEPS,
    args: Sequence[str] = (),
    stdin: str = "",
    backend: Backend = "auto",
    timeout: float | None = TIMEOUT,
    schema: Literal[1],
    focus: Sequence[str] | None = None,
) -> Trace: ...


@overload
def record(
    path: str | Path,
    call: str | None = None,
    *,
    lines: Collection[int] | None = None,
    max_steps: int = MAX_STEPS,
    args: Sequence[str] = (),
    stdin: str = "",
    backend: Backend = "auto",
    timeout: float | None = TIMEOUT,
    schema: int,
    focus: Sequence[str] | None = None,
) -> Trace | TraceV2: ...


def record(
    path: str | Path,
    call: str | None = None,
    *,
    lines: Collection[int] | None = None,
    max_steps: int = MAX_STEPS,
    args: Sequence[str] = (),
    stdin: str = "",
    backend: Backend = "auto",
    timeout: float | None = TIMEOUT,
    schema: int = 2,
    focus: Sequence[str] | None = None,
) -> Trace | TraceV2:
    """Run the file and record it.

    With call, the file is loaded as a module (its __main__ block doesn't run) and only the
    call, such as "dijkstra(G, 0)", is traced. Without it, the file runs as a script. With
    lines, line steps are kept only on those lines, but calls, returns and exceptions are kept
    wherever they are (format 1 keeps only the states on those lines). After max_steps states
    the trace is marked truncated and the program carries on untraced. The program's input is
    stdin, never the terminal, so it can't stop and wait: sys.stdin and its .buffer read it,
    and so do open(0) and os.read(0, n). Bytes it writes to sys.stdout.buffer are kept with
    its printed text.

    The file runs as `python path *args` would run it: sys.argv is [path, *args], and the
    file's folder comes first on sys.path, so it can import the files next to it. Both are put
    back afterwards, and the modules it imported from its folder are forgotten. With call, a
    sys.exit() while the file loads raises ExitedWhileLoading, since the call never ran.

    Whatever the program raises becomes the trace's error, even a BaseException such as
    asyncio's CancelledError. Exceptions, the result and the error are described without
    running the program's own __repr__ or __str__: see described() and printed().

    timeout is a time limit in seconds for the whole run, recorded or not (None for no limit).
    When it runs out, or on Ctrl+C, the program is stopped, and the trace keeps what was
    recorded, with "stopped" saying why. The time limit only works on the main thread.

    backend picks the event source; "auto" uses sys.monitoring when it can. Both record the
    same steps, so this only matters for testing and for working around a problem.

    schema is the trace format to write: 2 (SPEC.md §5b), which adds a row for every call and
    every exception that reaches the file's code, or 1, which RunReel wrote before.

    focus (format 2 only) picks the code recorded line by line, as runreel run --focus does
    (SPEC.md §5b.10): the rest of the file's code is recorded as calls without their lines.
    By default all of the file is focused.
    """
    if schema not in (1, 2):
        raise ValueError(f"RunReel writes trace formats 1 and 2, not {schema!r}")
    if focus is not None and schema == 1:
        raise ValueError("focus needs trace format 2")
    file = Path(path).resolve()
    text = file.read_text(encoding="utf-8-sig")  # drops a byte order mark, as Python itself does
    code = compile(text, str(file), "exec")
    name = "__main__" if call is None else "__runreel__"
    module = types.ModuleType(name)
    module.__file__ = str(file)
    recorder = (
        _Recorder(str(file), lines, max_steps)
        if schema == 1
        else _RecorderV2(str(file), lines, max_steps, code, focus)
    )
    source = open_source(recorder, backend)
    recorder.stop = source.stop
    deadline = Deadline(timeout, source.stop)
    recorder.check = deadline.check
    output = _Output(recorder)
    ending: dict[str, Any] = {}  # the run's result or error
    # A stop from the deadline ends the with block early, and its exit swallows the stop.
    with (
        _put_back(module, [str(path), *args], file.parent),
        contextlib.redirect_stdout(output),
        _input(stdin),
        deadline,
    ):
        entry = None
        if call is not None:
            try:
                exec(code, module.__dict__)  # define the functions, untraced
            except SystemExit as exit:
                raise ExitedWhileLoading(_EXIT_CODE.__get__(exit)) from None
            entry = compile(call, "<runreel call>", "eval")
        source.start(code)
        returned: object = None
        failure: BaseException | None = None
        finished = False
        try:
            if entry is None:
                exec(code, module.__dict__)
            else:
                returned = eval(entry, module.__dict__)
                finished = True
        except (TimeUp, KeyboardInterrupt):
            raise  # a stop, which the deadline's exit deals with
        except BaseException as error:
            failure = error
        finally:
            source.close()
        if issubclass(type(failure), SystemExit):
            exit_code = _exit_code(_EXIT_CODE.__get__(failure))
            if exit_code is not None:
                ending["error"] = recorder.error(f"SystemExit: {exit_code}", cast(Any, failure))
        elif failure is not None:
            ending["error"] = recorder.error(described(failure), failure)
        elif finished:
            ending["result"] = recorder.result(returned)
    if isinstance(recorder, _RecorderV2):
        return recorder.trace(file, text, call, ending, output, deadline.stopped)
    trace: Trace = {
        "schema": 1,
        "language": "python",
        "source": {"file": file.name, "text": text, "entry": call or ""},
        "steps": encode(recorder.states),
    }
    if "error" in ending:
        trace["error"] = ending["error"]
    elif "result" in ending:
        trace["result"] = ending["result"]
    output.finish()
    if output.chunks:
        trace["stdout"] = output.chunks
    if recorder.truncated:
        trace["truncated"] = True
    if deadline.stopped:
        trace["stopped"] = deadline.stopped
    return trace


@contextlib.contextmanager
def _put_back(module: types.ModuleType, argv: list[str], folder: Path) -> Iterator[None]:
    """Set the interpreter up for the program as `python file args` would, and afterwards put
    back everything the run could have changed in it: the module under its name, sys.argv,
    sys.path and the modules imported from the program's folder, any tracer or profiler it
    installed, for this thread or new ones, and the working directory."""
    name = module.__name__
    saved_module = sys.modules.get(name)
    sys.modules[name] = module  # dataclasses and pickling look the module up by name
    saved_argv, saved_path, imported = sys.argv, sys.path[:], set(sys.modules)
    tracer, profiler = sys.gettrace(), sys.getprofile()
    thread_tracer, thread_profiler = threading.gettrace(), threading.getprofile()
    cwd = _cwd()
    sys.argv = argv
    sys.path.insert(0, str(folder))
    try:
        yield
    finally:
        sys.argv = saved_argv
        sys.path[:] = saved_path
        _forget_imports(folder, imported)
        if saved_module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved_module
        # Only where it changed, so a C tracer such as coverage's isn't swapped for a slow copy.
        if sys.gettrace() is not tracer:
            sys.settrace(tracer)
        if sys.getprofile() is not profiler:
            sys.setprofile(profiler)
        threading.settrace(thread_tracer)  # None clears it
        threading.setprofile(thread_profiler)
        if cwd is not None and _cwd() != cwd:
            with contextlib.suppress(OSError):  # the folder may be gone
                os.chdir(cwd)


def _cwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:  # the working directory was deleted
        return None


class ExitedWhileLoading(Exception):
    """The file called sys.exit() while it was loaded for a call, so the call never ran."""

    def __init__(self, code: object) -> None:
        given = "" if code is None else printed(code)
        super().__init__(f"exited while loading (sys.exit({given}))")
        self.code = code


def _forget_imports(folder: Path, before: set[str]) -> None:
    """Forget the modules the program imported from its own folder, so the next run imports
    them afresh and they can't stand in for other modules of the same name. Only modules found
    in that folder itself go: a library that happens to live somewhere under it stays."""
    for name in set(sys.modules) - before:
        location = getattr(sys.modules.get(name), "__file__", None)
        if not location:
            continue
        found = Path(location).resolve()
        if found.parent == folder or found.is_relative_to(folder / name.partition(".")[0]):
            del sys.modules[name]


class _Recorder:
    def __init__(self, file: str, lines: Collection[int] | None, max_steps: int) -> None:
        self.file, self.max_steps = file, max_steps
        self.lines = None if lines is None else frozenset(lines)
        self.states: list[State] = []
        self.serializer = Serializer()
        self.truncated = False
        self.stop: Callable[[], None] = lambda: None  # set to the event source's stop()
        self.check: Callable[[], None] = lambda: None  # set to the deadline's check()
        self._fids: dict[int, int] = {}  # id() of a live frame -> its call id
        self._frames: dict[int, FrameType] = {}  # keeps those frames alive, so id() isn't reused
        self._next_fid = 1
        # call id -> the frame as last sent, and the objects its variables refer to
        self._kept: dict[int, tuple[Frame, list[object]]] = {}
        self._ran: set[int] = set()  # id() of each frame that has run since the last step

    def result(self, value: object) -> Value:
        """The call's return value. It is a heap object only if some state already showed it;
        otherwise it is stored printed, as the heap prints objects it can't show part by part."""
        result = self.serializer.value(value)
        shown = self.states[-1]["heap"] if self.states else {}
        if isinstance(result, dict) and "ref" in result and result["ref"] not in shown:
            return printed(value)
        return result

    def error(self, text: str, failure: BaseException) -> Any:
        """The trace's error, given its text and what the program raised: format 1 keeps the
        text."""
        return text

    def written_at(self) -> tuple[int, int | None]:
        """Where printed text goes in stdout: the step it follows (format 1 puts text printed
        before the first step with it), and for format 2 the call that printed it."""
        return max(len(self.states) - 1, 0), None

    def focused(self, code: CodeType) -> bool:
        """Whether code's lines are recorded: format 1 records all of the file's."""
        return True

    def probes(self, frame: FrameType, exception: object) -> bool:
        """Whether sys.settrace should send frame's next line: format 1 has them all."""
        return False

    def step(
        self, frame: FrameType, event: str, line: int, value: object = None, how: str | None = None
    ) -> None:
        """Record the state as the event in frame happens at line. value is the returned
        value or the exception. Format 1 has no use for how."""
        self.check()  # a stop that arrived while RunReel was busy lands here
        self._ran.add(id(frame))
        if self.lines is not None and line not in self.lines:
            self._ran.add(id(self._next_to_run(frame, event)))
            return
        if len(self.states) >= self.max_steps:
            self.truncated = True
            self.stop()
            return
        stack: list[FrameType] = []
        f: FrameType | None = frame
        while f is not None:
            if f.f_code.co_filename == self.file:
                stack.append(f)
            f = f.f_back
        frames = [
            self._frame(f, line if f is frame else f.f_lineno, self._fid(f))
            for f in reversed(stack)
        ]
        state: State = {"ev": cast(Event, event), "line": line, "stack": frames, "heap": {}}
        if event == "return":
            state["ret"] = self.serializer.value(value)
        elif event == "exception":
            state["exc"] = described(cast(BaseException, value))
        state["heap"] = self.serializer.heap()
        self.states.append(state)
        self._ran = {id(self._next_to_run(frame, event))}

    def done(self, frame: FrameType) -> None:
        """A call has returned or unwound: forget its frame, unless it can resume (a generator
        or coroutine keeps its call id from one resumption to the next)."""
        if not frame.f_code.co_flags & _RESUMABLE:
            fid = self._fids.pop(id(frame), 0)
            self._frames.pop(fid, None)
            self._kept.pop(fid, None)

    def _frame(self, f: FrameType, line: int, fid: int, fn: int | None = None) -> Frame:
        """f as a trace frame, with its id, and for format 2 its function's row in fns. One
        that hasn't run since it was last sent is sent again as it was, so a deep stack costs
        little per step: only a frame that runs can change its own variables, except a
        closure's, through its cells, and module level's, through global."""
        code = f.f_code
        kept = self._kept.get(fid)
        if (
            kept is not None
            and id(f) not in self._ran
            and not (code.co_cellvars or code.co_freevars)
            and code.co_name != "<module>"
        ):
            sent, objects = kept
            for x in objects:
                self.serializer.value(x)  # so this step's heap still has them
            return sent
        shown, objects = self._locals(f)
        made: Frame = {"fid": fid, "fn": code.co_name, "line": line, "locals": shown}
        if fn is not None:
            made["f"] = fn
        self._kept[fid] = (made, objects)
        return made

    def _next_to_run(self, frame: FrameType, event: str) -> FrameType | None:
        """The frame that runs on after this event: the same one, or after a return the nearest
        frame of the user's file below it."""
        if event != "return":
            return frame
        f = frame.f_back
        while f is not None and f.f_code.co_filename != self.file:
            f = f.f_back
        return f

    def _fid(self, frame: FrameType) -> int:
        fid = self._fids.get(id(frame))
        if fid is None:
            fid, self._next_fid = self._next_fid, self._next_fid + 1
            self._fids[id(frame)] = fid
            self._frames[fid] = frame
        return fid

    def _locals(self, frame: FrameType) -> tuple[dict[str, Value], list[object]]:
        """The frame's variables as trace values, and the objects among them."""
        top_level = frame.f_code.co_name == "<module>"
        shown: dict[str, Value] = {}
        objects: list[object] = []
        for name, value in frame.f_locals.items():
            if name.startswith(".") or (top_level and _hidden_at_top_level(name, value)):
                continue  # ".0" is a comprehension's hidden iterator
            shown[name] = sent = self.serializer.value(value)
            if isinstance(sent, dict) and "ref" in sent:
                objects.append(value)
        return shown, objects


_CALL_COLUMNS = ("f", "d", "fr", "ln", "s", "n", "a", "o", "r")
_EXCEPTION_COLUMNS = ("cls", "text", "c", "ln", "fate", "by", "ctx", "fl")
_CONTEXT: Any = BaseException.__dict__["__context__"]  # read as stored, without the program's code
_ENDS_LOOPS = (StopIteration, StopAsyncIteration)
_HOPS = 64  # library frames looked through for a call's parent before the whole chain is walked
_SWEEP = 1000  # suspended frames held between sweeps for the ones whose generator is gone
_NO_RETURN = object()
_Flight = tuple[BaseException, int]  # an exception in flight, and its row in exceptions


class _Entry:
    """A call on format 2's shadow stack (SPEC.md §5b.11): its row in calls, its frame, frame
    id and row in fns, and what the frame's next events are read against."""

    __slots__ = (
        "arriving",
        "fid",
        "fn",
        "focused",
        "frame",
        "pending",
        "raised_at",
        "resumed_at",
        "row",
        "through",
    )

    def __init__(
        self, row: int, frame: FrameType, fid: int, fn: int, resumed_at: int | None, focused: bool
    ) -> None:
        self.row, self.frame, self.fid, self.fn = row, frame, fid, fn
        self.focused = focused  # whether its lines are recorded
        self.pending: _Flight | None = None  # the exception in flight in this call
        self.arriving: list[_Flight] = []  # passed on by a callee, and not yet seen here
        self.raised_at: int | None = None  # f_lasti, if the frame's last event was an exception
        self.resumed_at = resumed_at  # f_lasti as a generator was resumed, until its next event
        self.through = False  # passing a throw() on through `yield from`, without running


class _RecorderV2(_Recorder):
    """Records trace format 2 (SPEC.md §5b). All the file's code is focused for now, so its
    steps are format 1's, and beside them it fills the tables: a row in calls for each
    activation of the file's code, a row in exceptions for each exception that reaches it, and
    the functions and classes they name.

    A shadow call stack stands in for format 1's walk up f_back. Each entry knows its call's
    row and the exception in flight there, and the stack repairs itself when an event goes
    missing, so a lost event can't give later calls the wrong parent.
    """

    def __init__(
        self,
        file: str,
        lines: Collection[int] | None,
        max_steps: int,
        module: CodeType,
        focus: Sequence[str] | None = None,
    ) -> None:
        super().__init__(file, lines, max_steps)
        self.serializer = Serializer(v2=True)
        self.fns = Fns(module)
        self.focus_given = list(focus or [])
        self.focus = Focus(Path(file).name, self.focus_given)
        self._wants: dict[int, tuple[CodeType, bool]] = {}  # id(code) -> (code, focused)
        self.steps = Encoder(self.serializer.objs)
        self.calls: dict[str, list[Any]] = {column: [] for column in _CALL_COLUMNS}
        self.exceptions: dict[str, list[Any]] = {column: [] for column in _EXCEPTION_COLUMNS}
        self.stack: list[_Entry] = []
        self.limit: Literal["", "steps", "calls"] = ""  # the limit recording stopped at
        self.over: dict[str, int] = {}  # exceptions past MAX_EXCEPTIONS
        self.resynced = 0  # repairs to the stack after a missed event
        self._instructions = Instructions()
        # Generators and coroutines that yielded: id(frame) -> (frame, the row it began in).
        self._suspended: dict[int, tuple[FrameType, int]] = {}
        self._since_sweep = 0
        self._alone: int | None = None  # sys.getrefcount of a frame only the recorder holds
        # Exceptions in flight, by id(), held so that the id isn't reused while they are.
        self._flights: dict[int, _Flight] = {}
        self._escaped: _Flight | None = None  # the last to leave the outermost call

    def focused(self, code: CodeType) -> bool:
        """Whether code's lines are recorded, decided the first time it's asked about."""
        known = self._wants.get(id(code))
        if known is None or known[0] is not code:
            qualname = self.fns.qualname(code) or code.co_name
            known = self._wants[id(code)] = (code, self.focus.focused(self.focus.entry, qualname))
        return known[1]

    def step(
        self, frame: FrameType, event: str, line: int, value: object = None, how: str | None = None
    ) -> None:
        """Record the event: a state for the steps, and the rows it begins or ends. Code that
        isn't focused gets its rows but no steps."""
        self.check()  # a stop that arrived while RunReel was busy lands here
        self._ran.add(id(frame))
        if event == "call":
            focused = self.focused(frame.f_code)
            if self._room(call=True, step=focused):
                self._call(frame, line, focused)
            return
        entry = self._find(frame)
        if entry is None:
            return
        if (
            not entry.focused
            and event == "exception"
            and self._internal(frame, value)
            and not any(flight[0] is value for flight in entry.arriving)
        ):
            # A StopIteration that only ends a loop isn't recorded in code without lines: no
            # step shows it. One that a recorded call unwound with still arrives.
            return
        shown = entry.focused and (event != "line" or self.lines is None or line in self.lines)
        if shown and not self._room(call=False):
            return
        arrived = None
        if entry.arriving:
            arrived = self._settle(entry, value if event == "exception" else None)
        if event == "line":
            entry.raised_at = entry.resumed_at = None
            if shown:
                self._add(self._state("line", line), entry)
        elif event == "exception":
            self._raise(entry, line, cast(BaseException, value), arrived)
        else:
            self._leave(entry, line, value, how)

    def done(self, frame: FrameType) -> None:
        """Nothing more to do: a call leaves format 2's stack as its return is recorded."""

    def result(self, value: object) -> Value:
        """The call's return value, as a label: it needn't be in the last step's heap."""
        return self.serializer.label(value)

    def error(self, text: str, failure: BaseException) -> Error:
        """The trace's error: its text, and its row in exceptions if it reached the file's
        code (-1 if it didn't)."""
        x = -1
        for flight in (self._escaped, self._flights.get(id(failure))):
            if flight is not None and flight[0] is failure:
                x = flight[1]
        return {"text": text if len(text) <= MAX_ERROR else text[:MAX_ERROR] + "…", "x": x}

    def written_at(self) -> tuple[int, int | None]:
        """The last step before printed text (-1 for none), and the call printing it (-1 for
        none)."""
        return len(self.steps) - 1, self.stack[-1].row if self.stack else -1

    def trace(
        self,
        file: Path,
        text: str,
        call: str | None,
        ending: dict[str, Any],
        output: _Output,
        stopped: Literal["timeout", "interrupt"] | None,
    ) -> TraceV2:
        """The whole trace, once the run is over. ending holds its result or error."""
        total = len(self.steps)
        n = list(self.calls["n"])
        begun = self.calls["s"]
        for entry in self.stack:  # still running when recording ended
            n[entry.row] = total - begun[entry.row]
        deltas = [now - before for before, now in zip([0, *begun], begun, strict=False)]
        calls = {**self.calls, "n": n, "s": deltas}
        run: Run = {
            "how": "script" if call is None else "call",
            "entry": call or "",
            "file": 0,
            "focus": self.focus_given or [file.name],
        }
        if self.lines is not None:
            run["lines"] = [[0, first, last] for first, last in _ranges(self.lines)]
        trace: TraceV2 = {
            "schema": 2,
            "language": "python",
            "python": platform.python_version(),
            "run": run,
            "files": [{"path": file.name, "text": text, "tries": tries(text)}],
            "fns": self.fns.rows,
            "classes": self.serializer.classes,
            "objs": self.serializer.objs,
            "calls": cast(Calls, calls),
            "exceptions": cast(Exceptions, self.exceptions),
            "steps": self.steps.steps(),
            "limits": {
                "steps": self.max_steps,
                "calls": MAX_CALLS,
                "objects": self.serializer.max_objects,
            },
        }
        if self.over:
            trace["limits"]["over"] = self.over
        if self.resynced:
            trace["resynced"] = self.resynced
        if "error" in ending:
            trace["error"] = ending["error"]
        elif "result" in ending:
            trace["result"] = ending["result"]
        output.finish()
        if output.chunks:
            trace["stdout"] = output.chunks
        if self.limit:
            trace["truncated"] = self.limit
        if stopped:
            trace["stopped"] = stopped
        return trace

    def _room(self, call: bool, step: bool = True) -> bool:
        """Whether there's room for another step (if step) and another call (if call). If not,
        recording stops."""
        if step and len(self.steps) >= self.max_steps:
            self.limit = "steps"
        elif call and len(self.calls["f"]) >= MAX_CALLS:
            self.limit = "calls"
        else:
            return True
        self.truncated = True
        self.stop()
        return False

    def _call(self, frame: FrameType, line: int, focused: bool) -> None:
        """A call begins, or a generator or coroutine resumes. Its row is added after its
        step's state is made, so ids are given in the same order as in format 1. A call
        without its lines gets its row and no step."""
        stack = self.stack
        if stack and stack[-1].through and stack[-1].frame is frame:
            # A generator a throw() passed through runs itself now, in the same activation.
            # An exception it passed on is still arriving: its next event says so.
            entry = stack[-1]
            entry.through, entry.resumed_at = False, frame.f_lasti
            if focused:
                state = self._state("call", line)
                state["how"] = "resume"
                self._add(state, entry)
            return
        parent = self._parent(frame)
        if parent is not None and parent.arriving and frame.f_back is parent.frame:
            self._settle(parent)  # a call the parent makes itself is an event of its own
        code = frame.f_code
        resumable = bool(code.co_flags & _RESUMABLE)
        row = len(self.calls["f"])
        held = self._suspended.pop(id(frame), None)
        if held is not None and held[0] is frame:
            back, fid = row - held[1], held[1] + 1
        elif resumable and self._instructions.started(frame):
            back, fid = -1, row + 1  # began before recording, or on another thread
        else:
            back, fid = 0, row + 1
        fn = self.fns.index(code, focused)
        entry = _Entry(row, frame, fid, fn, frame.f_lasti if resumable else None, focused)
        self.stack.append(entry)
        begun = len(self.steps)
        if focused:
            state = self._state("call", line)
            if back:
                state["how"] = "resume"
            self._add(state, entry)
        line_there = parent.frame.f_lineno if parent is not None else 0
        self._open(fn, back, line_there, begun, [] if back else self._arguments(frame, fn))

    def _open(self, fn: int, back: int, line_there: int, begun: int, args: list[Value]) -> None:
        """Add the row of the call on top of the stack, which stays open (o 3) until its end
        is seen. line_there is the line its parent was at, and begun the steps so far."""
        cells = (fn, len(self.stack) - 1, back, line_there, begun, 0, args, 3, None)
        for column, cell in zip(_CALL_COLUMNS, cells, strict=True):
            self.calls[column].append(cell)

    def _arguments(self, frame: FrameType, fn: int) -> list[Value]:
        """A label for each of the call's parameters, read from its frame as it begins."""
        names: list[str] = self.fns.rows[fn][3]
        if not names:
            return []
        variables = frame.f_locals
        labels: list[Value] = []
        for param in names:
            name = param.lstrip("*")
            value = variables.get(name)
            if name.startswith("."):  # a comprehension's hidden iterator, which steps never show
                labels.append({"cls": self.serializer.class_of(type(value))})
            else:
                labels.append(self.serializer.label(value))
        return labels

    def _parent(self, frame: FrameType) -> _Entry | None:
        """The entry frame's call was made from, or None for a root. If the nearest frame of
        the file up frame's f_back chain isn't the top entry's, events were missed: entries
        whose frames aren't on the chain are dropped.

        One frame of the file may stand between them without running: a generator in a
        `yield from` (or a coroutine in an await) that a throw() passes through, on to the one
        it delegates to. It stays suspended, and the call is the top entry's."""
        stack = self.stack
        if not stack:
            return None
        top = stack[-1]
        f = frame.f_back
        through: list[tuple[FrameType, int]] = []
        for _ in range(_HOPS):
            if f is None or f is top.frame:
                break
            if f.f_code.co_filename == self.file:
                held = self._suspended.get(id(f))
                if held is None or held[0] is not f:
                    break
                through.append(held)
            f = f.f_back
        if f is top.frame:
            for held in reversed(through):
                self._pass_through(*held)
            return stack[-1]
        chain: set[int] = set()
        f = frame.f_back
        while f is not None:
            chain.add(id(f))
            f = f.f_back
        if id(top.frame) not in chain:
            while stack and id(stack[-1].frame) not in chain:
                self._lose(stack.pop())
            self.resynced += 1
        return stack[-1] if stack else None

    def _pass_through(self, frame: FrameType, first: int) -> None:
        """Put a suspended generator back on the stack, as a resumption without a step of its
        own: a throw() into it is being passed on through its `yield from` (or await), which
        links its frame in without running it."""
        del self._suspended[id(frame)]
        parent = self.stack[-1]
        row = len(self.calls["f"])
        focused = self.focused(frame.f_code)
        fn = self.fns.index(frame.f_code, focused)
        entry = _Entry(row, frame, first + 1, fn, None, focused)
        entry.through = True
        self.stack.append(entry)
        self._open(fn, row - first, parent.frame.f_lineno, len(self.steps), [])

    def _find(self, frame: FrameType) -> _Entry | None:
        """frame's entry, normally the top one. If it's lower down, events were missed, and
        the entries above it are dropped; if it isn't on the stack, the event is ignored."""
        stack = self.stack
        if stack and stack[-1].frame is frame:
            return stack[-1]
        self.resynced += 1
        for depth in range(len(stack) - 2, -1, -1):
            if stack[depth].frame is frame:
                while len(stack) > depth + 1:
                    self._lose(stack.pop())
                return stack[-1]
        return None

    def _lose(self, entry: _Entry) -> None:
        """Drop an entry whose end was missed. Its row stays open (o 3), and whatever was in
        flight there stays in flight."""
        self.calls["n"][entry.row] = len(self.steps) - self.calls["s"][entry.row]
        self._kept.pop(entry.fid, None)

    def _settle(self, entry: _Entry, exception: object = None) -> _Flight | None:
        """entry's frame has an event of its own, so each exception a callee passed on to it
        has either arrived, if this is that exception's event, or been stopped on the way, by
        code that isn't recorded or by the interpreter. Returns the one that arrived."""
        arrived = None
        for flight in entry.arriving:
            if arrived is None and flight[0] is exception:
                arrived = flight
            else:
                self._stop(flight, entry.row, ExceptionFlag.STOPPED_OUTSIDE)
        entry.arriving = []
        return arrived

    def _raise(
        self, entry: _Entry, line: int, exception: BaseException, arrived: _Flight | None
    ) -> None:
        """An exception event: one that's in flight here keeps its row, and any other gets a
        new one. An exception that was pending here is stopped by it: it was caught, or
        replaced by this one."""
        pending = entry.pending
        if arrived is not None:
            flight = arrived
        elif pending is not None and pending[0] is exception:
            flight = pending
        else:
            flight = self._exception(entry, line, exception)
        if pending is not None and pending is not flight:
            self._stop(pending, entry.row)
        entry.pending = flight
        entry.raised_at, entry.resumed_at = entry.frame.f_lasti, None
        if entry.focused:
            state = self._state("exception", line)
            state["x"] = flight[1]
            self._add(state, entry)

    def probes(self, frame: FrameType, exception: object) -> bool:
        """Whether sys.settrace should send frame's next line, to see whether a handler runs:
        for code that can resume and is recorded without its lines, after an exception that
        isn't internal."""
        code = frame.f_code
        return (
            bool(code.co_flags & _RESUMABLE)
            and not self.focused(code)
            and not self._internal(frame, exception)
        )

    def _internal(self, frame: FrameType, exception: object) -> bool:
        """Whether an exception is a StopIteration only ending a loop, a yield from or an
        await, which code without lines doesn't record."""
        return issubclass(type(exception), _ENDS_LOOPS) and self._instructions.internal(frame)

    def _exception(self, entry: _Entry, line: int, exception: BaseException) -> _Flight:
        """A new row in exceptions, still in flight (fate 2), or -1 once the table is full."""
        table = self.exceptions
        if len(table["cls"]) >= MAX_EXCEPTIONS:
            self.over["exceptions"] = self.over.get("exceptions", 0) + 1
            return exception, -1
        frame = entry.frame
        text, from_args = exception_text(exception)
        flags = ExceptionFlag.TEXT_FROM_ARGS if from_args else ExceptionFlag(0)
        if self._internal(frame, exception):
            flags |= ExceptionFlag.INTERNAL
        if entry.resumed_at is not None and entry.resumed_at == frame.f_lasti:
            flags |= ExceptionFlag.THROWN_IN  # by throw() or close(), as the frame resumed
        if self._instructions.at_call(frame):
            flags |= ExceptionFlag.AT_CALL
        ctx = -1
        context = _CONTEXT.__get__(exception)
        if context is not None:
            known = self._flights.get(id(context))
            if known is not None and known[0] is context:
                ctx = known[1]
        flight = (exception, len(table["cls"]))
        cells = (
            self.serializer.class_of(type(exception)),
            text,
            entry.row,
            line,
            2,  # in flight, until its fate is seen
            -1,
            ctx,
            int(flags),
        )
        for column, cell in zip(_EXCEPTION_COLUMNS, cells, strict=True):
            table[column].append(cell)
        self._flights[id(exception)] = flight
        return flight

    def _stop(self, flight: _Flight, row: int, flags: int = 0) -> None:
        """The exception stopped in call row (fate 0): caught or replaced there, or with
        STOPPED_OUTSIDE, stopped by code that isn't recorded or by the interpreter."""
        exception, x = flight
        if self._flights.get(id(exception)) is flight:
            del self._flights[id(exception)]
        if x >= 0:
            table = self.exceptions
            table["fate"][x], table["by"][x] = 0, row
            table["fl"][x] |= flags

    def _leave(self, entry: _Entry, line: int, value: object, how: str | None) -> None:
        """The call returned, yielded or unwound. Unwinding passes its pending exception on to
        the call below, whose next event says whether it arrived there; unwinding the
        outermost call lets it out (fate 1)."""
        frame = entry.frame
        if how is None:  # sys.settrace doesn't say which
            how = self._instructions.left(
                frame,
                bool(frame.f_code.co_flags & _RESUMABLE),
                entry.raised_at == frame.f_lasti,
                value,
            )
        pending = entry.pending
        unwound = how == "unwind"
        x = pending[1] if pending is not None else -1
        if entry.focused:
            state = self._state("return", line, _NO_RETURN if unwound else value)
            if how != "return":
                state["how"] = cast(How, how)
            if unwound:
                state["x"] = x
            self.steps.add(state)
        row, calls, stack = entry.row, self.calls, self.stack
        calls["n"][row] = len(self.steps) - calls["s"][row]
        stack.pop()
        if unwound:
            calls["o"][row], calls["r"][row] = 2, x
            if pending is not None:
                if stack:
                    stack[-1].arriving.append(pending)
                else:
                    self._escape(pending)
        else:
            calls["o"][row] = 1 if how == "yield" else 0
            calls["r"][row] = self.serializer.label(value)
            if pending is not None:
                self._stop(pending, row)
        if how == "yield":
            self._suspend(frame, entry.fid - 1)
            while stack and stack[-1].through:  # each `yield from` it passed through yields it
                passed = stack.pop()
                calls["n"][passed.row] = len(self.steps) - calls["s"][passed.row]
                calls["o"][passed.row], calls["r"][passed.row] = 1, calls["r"][row]
                self._suspend(passed.frame, passed.fid - 1)
        else:
            self._kept.pop(entry.fid, None)
        if entry.focused:
            self._ran = {id(stack[-1].frame)} if stack else set()
        elif stack:  # no step was made, so whatever ran since the last one still counts
            self._ran.add(id(stack[-1].frame))

    def _escape(self, flight: _Flight) -> None:
        """The exception left the outermost recorded call (fate 1)."""
        exception, x = flight
        if self._flights.get(id(exception)) is flight:
            del self._flights[id(exception)]
        if x >= 0:
            self.exceptions["fate"][x] = 1
        self._escaped = flight

    def _suspend(self, frame: FrameType, first: int) -> None:
        """Hold a frame that yielded, so that its next resumption is known as one."""
        self._suspended[id(frame)] = (frame, first)
        self._since_sweep += 1
        if self._since_sweep >= _SWEEP:
            self._since_sweep = 0
            self._sweep()

    def _sweep(self) -> None:
        """Let go of suspended frames that only the recorder still holds: their generator is
        gone, and one collected while suspended outside a try ends without any event."""
        if not hasattr(sys, "getrefcount"):
            return
        if self._alone is None:
            self._alone = _alone()
        for key, count in _counts(self._suspended):
            if count <= self._alone:
                del self._suspended[key]

    def _state(self, event: Event, line: int, ret: object = _NO_RETURN) -> State:
        """The state for a step: each frame on the stack, the running one at line, any value
        returned, and the heap they reach."""
        stack = self.stack
        top = len(stack) - 1
        frames = [
            self._frame(e.frame, line if depth == top else e.frame.f_lineno, e.fid, e.fn)
            for depth, e in enumerate(stack)
        ]
        state: State = {"ev": event, "line": line, "stack": frames, "heap": {}}
        if ret is not _NO_RETURN:
            state["ret"] = self.serializer.value(ret)
        state["heap"] = self.serializer.heap()
        return state

    def _add(self, state: State, entry: _Entry) -> None:
        self.steps.add(state)
        self._ran = {id(entry.frame)}


def _counts(held: dict[int, tuple[FrameType, int]]) -> list[tuple[int, int]]:
    """sys.getrefcount of each held frame, by key, always measured the same way."""
    return [(key, sys.getrefcount(entry[0])) for key, entry in list(held.items())]


def _alone() -> int:
    """What _counts gives for a frame whose generator is gone."""

    def probe() -> Iterator[FrameType]:
        yield sys._getframe()

    generator = probe()
    held = {0: (next(generator), 0)}
    del generator
    return _counts(held)[0][1]


def _ranges(lines: Collection[int]) -> list[tuple[int, int]]:
    """Line numbers as runs of consecutive lines, [(first, last), ...]."""
    runs: list[list[int]] = []
    for n in sorted(lines):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return [(first, last) for first, last in runs]


@contextlib.contextmanager
def _input(text: str) -> Iterator[None]:
    """Give the program text as its standard input: as sys.stdin, with a .buffer like the real
    one, and as file descriptor 0 itself, which open(0), os.read(0, n) and sys.stdin.fileno()
    use. Afterwards descriptor 0 is runreel's own again."""
    saved = sys.stdin
    try:
        held: int | None = os.dup(0)
    except OSError:  # runreel itself was started without a standard input
        held = None
    with tempfile.TemporaryFile() as data:
        data.write(text.encode())
        data.seek(0)
        os.dup2(data.fileno(), 0)
        given = open(0, encoding="utf-8", closefd=False)  # noqa: SIM115 (closed below)
        sys.stdin = given
        try:
            yield
        finally:
            sys.stdin = saved
            with contextlib.suppress(ValueError, OSError):  # the program may have detached it
                given.close()
            if held is None:
                with contextlib.suppress(OSError):
                    os.close(0)
            else:
                os.dup2(held, 0)
                os.close(held)


def _hidden_at_top_level(name: str, value: object) -> bool:
    """Module-level names that aren't the program's data: dunders, imports, functions, classes."""
    # issubclass, since isinstance can ask the object for its __class__, running its code
    return name.startswith("__") or issubclass(type(value), _HIDDEN_AT_TOP_LEVEL)


def _exit_code(code: object) -> str | None:
    """sys.exit()'s argument as the trace's error gives it, or None for one that means
    success: None, 0 or False. Python prints a string as it is, and anything else printed."""
    if code is None or ((type(code) is int or type(code) is bool) and not code):
        return None
    return code if type(code) is str else printed(code)


class _Output(io.TextIOBase):
    """Captures printed text as [step, text] pairs (format 2: [step, text, call]), joining
    writes made during the same step (and call).
    Past MAX_OUTPUT characters, printed text is only counted, so heavy printing can't swell the
    trace or use up memory. Bytes written to its .buffer are kept as text too."""

    def __init__(self, recorder: _Recorder) -> None:
        self.recorder = recorder
        self.chunks: list[list[Any]] = []
        self.kept = 0
        self.dropped = 0
        self.buffer = _Bytes(self)

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        n = len(text)
        room = MAX_OUTPUT - self.kept
        if n > room:
            self.dropped += n - max(room, 0)
            text = text[: max(room, 0)]
            if not text:
                return n
        self.kept += len(text)
        self._keep(text)
        return n

    def finish(self) -> None:
        """Keep what's left of a character half-written to .buffer, then note how much printed
        text wasn't kept, if any."""
        self.buffer.finish()
        if self.dropped:
            self._keep(f"\n… {self.dropped:,} more characters were printed but not kept\n")

    def _keep(self, text: str) -> None:
        step, call = self.recorder.written_at()
        last = self.chunks[-1] if self.chunks else None
        if last is not None and last[0] == step and (call is None or last[2] == call):
            last[1] += text
        else:
            self.chunks.append([step, text] if call is None else [step, text, call])


class _Bytes(io.BufferedIOBase):
    """The captured output's .buffer, for the contest idiom sys.stdout.buffer.write(...): bytes
    are decoded as UTF-8 and kept with the printed text, and a character split between two
    writes is joined up again."""

    def __init__(self, text: _Output) -> None:
        self.text = text
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def writable(self) -> bool:
        return True

    def write(self, data: ReadableBuffer, /) -> int:
        chunk = bytes(data)
        decoded = self.decoder.decode(chunk)
        if decoded:
            self.text.write(decoded)
        return len(chunk)

    def finish(self) -> None:
        rest = self.decoder.decode(b"", final=True)
        if rest:
            self.text.write(rest)
