from __future__ import annotations

import json
import os
import sys
import threading
import types
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from test_codec import canonical, load_states
from test_schema import VALIDATOR

from runreel.trace import State, Trace, TraceV2, decode, dumps, tracer
from runreel.trace.events import Backend
from runreel.trace.tracer import ExitedWhileLoading

FIXTURES = Path(__file__).parent / "fixtures"


def record(path: str | Path, call: str | None = None, **options: Any) -> TraceV2:
    """The run, recorded in format 2, as runreel run records it."""
    trace: TraceV2 = tracer.record(path, call, schema=2, **options)
    return trace


def states(trace: Trace | TraceV2) -> list[State]:
    """Each step's state, with the names from the trace's tables."""
    return list(decode(trace))


def output(trace: TraceV2) -> str:
    """All the program printed."""
    return "".join(chunk[1] for chunk in trace.get("stdout", []))


def class_of(trace: TraceV2, label: Any) -> str:
    """The name of the class of the object a label refers to."""
    return str(trace["classes"][trace["objs"][label["ref"] - 1]][1])


def program(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "prog.py"
    path.write_text(text, encoding="utf-8")
    return path


def test_values_python_can_hold_but_not_print_or_encode_dont_break_the_run(
    tmp_path: Path,
) -> None:
    # A 5,001-digit int is past Python's limit for printing one, a lone surrogate (half an
    # emoji) can't be written as UTF-8, and an error's text holds an object's address.
    path = program(
        tmp_path,
        "def f():\n    big = 10 ** 5000\n    half = '\\ud83d'\n"
        "    raise ValueError(f'bad {object()}')\n",
    )
    trace = record(path, "f()")
    assert trace["error"]["text"] == "ValueError: bad <object object>"
    text = dumps(trace)
    text.encode("utf-8")
    assert "\\ud83d" in text
    assert json.loads(text) == json.loads(json.dumps(trace))  # and reads back the same
    state = states(trace)[-1]
    locals_ = state["stack"][-1]["locals"]
    assert locals_["half"] == "\ud83d"
    big = locals_["big"]
    if hasattr(sys, "set_int_max_str_digits"):
        assert isinstance(big, dict)
        assert state["heap"][big["ref"]].get("v") == "<int with 5,001 digits>"


def test_printed_text_past_the_limit_is_counted_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tracer, "MAX_OUTPUT", 25)
    path = program(tmp_path, "def f():\n    for i in range(5):\n        print('x' * 9)\n")
    printed = output(record(path, "f()"))
    assert (
        printed == "xxxxxxxxx\nxxxxxxxxx\nxxxxx\n… 25 more characters were printed but not kept\n"
    )


def test_reproduces_the_hand_written_reference_states() -> None:
    # Format 1's reference; test_trace_v2.py holds format 2's.
    trace = tracer.record(FIXTURES / "front.py", "front([3, -1], [])", schema=1)
    assert canonical(states(trace)) == canonical(load_states("sample-states.json"))
    assert trace["result"] == {"ref": 1}
    VALIDATOR.validate(json.loads(dumps(trace)))


def test_lines_keeps_only_the_selected_lines(tmp_path: Path) -> None:
    text = "def f(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s\n"
    # As format 1 does; format 2 also keeps every call, return and exception: test_record_v2.py.
    trace = tracer.record(program(tmp_path, text), "f(3)", lines=range(3, 5), schema=1)
    shown = [(s["ev"], s["line"]) for s in states(trace)]
    assert shown == [("line", 3), ("line", 4)] * 3 + [("line", 3)]
    assert trace["result"] == 3


def test_stops_recording_at_max_steps_but_finishes_the_run(tmp_path: Path) -> None:
    path = program(
        tmp_path, "def f():\n    n = 0\n    while n < 1000:\n        n += 1\n    return n\n"
    )
    trace = record(path, "f()", max_steps=10)
    assert len(trace["steps"]) == 10
    assert trace["truncated"] == "steps"
    assert trace["result"] == 1000
    assert sys.gettrace() is None


def test_runs_the_file_the_way_python_does(tmp_path: Path) -> None:
    # Its folder comes first on sys.path and sys.argv is the file and its arguments, then
    # both are put back, and the module it imported from its folder is forgotten.
    (tmp_path / "helper.py").write_text("def twice(x):\n    return 2 * x\n")
    path = program(tmp_path, "import sys\nimport helper\n\nprint(sys.argv, helper.twice(21))\n")
    argv, search = sys.argv[:], sys.path[:]
    trace = record(path, args=["--n", "5"])
    assert output(trace) == f"{[str(path), '--n', '5']} 42\n"
    assert "error" not in trace
    assert sys.argv == argv and sys.path == search
    assert "helper" not in sys.modules


def test_a_call_can_use_the_files_next_to_it(tmp_path: Path) -> None:
    (tmp_path / "helper.py").write_text("SCALE = 3\n")
    path = program(tmp_path, "import helper\n\ndef f(x):\n    return x * helper.SCALE\n")
    assert record(path, "f(2)")["result"] == 6
    assert "helper" not in sys.modules


def test_only_the_programs_own_modules_are_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "helper.py").write_text("")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "part.py").write_text("")
    site = tmp_path / "venv" / "site-packages"  # a library that happens to live under the folder
    site.mkdir(parents=True)
    (site / "library.py").write_text("")
    monkeypatch.syspath_prepend(str(site))
    try:
        record(program(tmp_path, "import helper, library, pkg.part\n"))
        assert {"helper", "pkg", "pkg.part"}.isdisjoint(sys.modules)
        assert "library" in sys.modules
    finally:
        sys.modules.pop("library", None)


def test_exiting_while_the_file_loads_for_a_call_is_an_error(tmp_path: Path) -> None:
    path = program(tmp_path, "import sys\nsys.exit(3)\n\ndef f():\n    return 1\n")
    with pytest.raises(ExitedWhileLoading, match=r"exited while loading \(sys\.exit\(3\)\)"):
        record(path, "f()")


def test_anything_the_program_raises_is_its_error(tmp_path: Path) -> None:
    path = program(
        tmp_path,
        "import asyncio\n\nclass Abort(BaseException):\n    pass\n\n"
        "def f(error):\n    raise error\n",
    )
    assert record(path, "f(Abort('given up'))")["error"]["text"] == "Abort: given up"
    trace = record(path, "f(asyncio.CancelledError())")
    assert trace["error"]["text"] == "CancelledError" and "stopped" not in trace


def test_environment_values_never_reach_the_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reels get shared, and the environment holds keys and tokens: os.environ and os.environb
    # are shown by name wherever they turn up, never with their values.
    planted = "planted-7f3a9c-value"
    monkeypatch.setenv("RUNREEL_PLANTED", planted)
    text = (
        "import os\n\n"
        "class Box:\n    def __init__(self, env):\n        self.env = env\n\n"
        "def f():\n"
        "    env = os.environ\n"
        "    raw = getattr(os, 'environb', None)\n"
        "    box = Box(env)\n"
        "    held = [env, raw]\n"
        "    named = {'env': env, 'raw': raw}\n"
        "    get = env.get\n"
        "    return env\n\n"
        "def g():\n    return 1\n"
    )
    path = program(tmp_path, text)
    trace = record(path, "f()")
    assert planted not in dumps(trace)
    shown = {obj["v"] for s in states(trace) for obj in s["heap"].values() if obj["t"] == "repr"}
    assert "os.environ (values not recorded)" in shown
    assert "<bound method Mapping.get of os.environ (values not recorded)>" in shown
    if hasattr(os, "environb"):
        assert "os.environb (values not recorded)" in shown
    # A result that no step held is a label naming its class, so it is never printed, and
    # os.environ printed lists every value.
    held = record(path, "(g(), os.environ, [os.environ])")
    assert planted not in dumps(held) and class_of(held, held["result"]) == "tuple"


def test_the_result_and_error_are_described_without_the_programs_repr_or_str(
    tmp_path: Path,
) -> None:
    # A result no step held is a label naming its class, and an error with its own __str__ is
    # given by its arguments, so the program's __repr__ and __str__ never run, working or broken.
    path = program(
        tmp_path,
        "class Shown:\n    def __repr__(self):\n        return 'shown'\n\n"
        "class Broken:\n    def __repr__(self):\n        raise ValueError\n\n"
        "class Oops(Exception):\n    def __str__(self):\n        return 'oops'\n\n"
        "class Mute(Exception):\n    def __str__(self):\n        raise ValueError\n\n"
        "def nothing():\n    return None\n\n"
        "def fail(error):\n    raise error\n",
    )
    shown, broken = record(path, "nothing() or Shown()"), record(path, "nothing() or Broken()")
    oops, mute = record(path, "fail(Oops())"), record(path, "fail(Mute())")
    assert class_of(shown, shown["result"]) == "Shown"
    assert class_of(broken, broken["result"]) == "Broken"
    assert (oops["error"]["text"], mute["error"]["text"]) == ("Oops()", "Mute()")
    for trace in (shown, broken, oops, mute):
        called = {frame["fn"] for state in states(trace) for frame in state["stack"]}
        assert called <= {"nothing", "fail"}


BACKENDS = ["settrace"] + (["monitoring"] if sys.version_info >= (3, 12) else [])
DEEP = "def f(n):\n    if n:\n        return 1 + f(n - 1)\n    return 0\n"
# Programs where a frame below the running one changes, or could seem to.
WAITING: dict[str, tuple[str, str | None, dict[str, Any]]] = {
    "deep recursion": (DEEP, "f(40)", {}),
    "a comprehension sets a variable, then calls": (
        "class B:\n    @property\n    def d(self):\n        return 2\n\n"
        "def f(bs):\n    return [b.d for b in bs]\n",
        "f([B(), B()])",
        {},
    ),
    "one line assigns, then calls": (
        "def g(x):\n    return x\n\ndef f():\n    a = 1; b = g(a)\n    return b\n",
        "f()",
        {},
    ),
    "a closure changes the call below": (
        "def f():\n    total = 0\n\n    def add(n):\n        nonlocal total\n        total += n\n\n"
        "    for i in range(3):\n        add(i)\n    return total\n",
        "f()",
        {},
    ),
    "a function changes a global": (
        "count = 0\n\ndef bump():\n    global count\n    count += 1\n\n"
        "for _ in range(3):\n    bump()\n",
        None,
        {},
    ),
    "--lines skips the steps where the call below changes": (
        "def g(x):\n    y = x * 2\n    return y\n\n"
        "def f():\n    a = g(1); b = g(a)\n    return b\n",
        "f()",
        {"lines": [2]},  # g returns unrecorded, then f sets a with no step of its own
    ),
}


@pytest.mark.parametrize("backend", BACKENDS)
def test_recording_runs_none_of_the_programs_code(tmp_path: Path, backend: Backend) -> None:
    weird = program(
        tmp_path,
        "class Weird(list):\n    def __len__(self):\n        raise RuntimeError('no len')\n\n"
        "def total():\n    w = Weird([1, 2, 3])\n    s = 0\n    for x in w:\n"
        "        s += x\n    return s\n",
    )
    trace = record(weird, "total()", backend=backend)
    assert trace["result"] == 6 and "error" not in trace  # it used to fail on RunReel's len()
    watched = tmp_path / "watched.py"
    watched.write_text(
        "seen = []\n\nclass Guarded:\n    def __getattribute__(self, name):\n"
        "        seen.append(name)\n        return object.__getattribute__(self, name)\n\n"
        "g = Guarded()\nx = 1\nprint(len(seen))\n"
    )
    assert output(record(watched, backend=backend)) == "0\n"


# Classes whose __repr__, __str__ and metaclass note that they ran, in probe_log, a module the
# test puts in sys.modules, so that what runs after recording stops is noted too.
PROBES = """\
import probe_log


def note(what):
    if probe_log.armed:
        probe_log.called.append(what)


class Meta(type):
    def __getattribute__(cls, name):
        note("class." + name)
        return type.__getattribute__(cls, name)

    def __getattr__(cls, name):
        note("class." + name + ", missing")
        raise AttributeError(name)

    def __eq__(cls, other):
        note("class ==")
        return cls is other

    def __hash__(cls):
        note("hash(class)")
        return 0

    def __repr__(cls):
        note("repr(class)")
        return "Meta"


class Loud(metaclass=Meta):
    def __repr__(self):
        note("repr")
        return "loud"

    def __str__(self):
        note("str")
        return "loud"

    def method(self):
        return 1


class Bare(metaclass=Meta):
    __slots__ = ()

    def __repr__(self):
        note("repr")
        return "bare"


class Many(list, metaclass=Meta):
    pass


class Oops(Exception, metaclass=Meta):
    def __str__(self):
        note("str")
        return "oops"


def run():
    probe_log.armed = True
    loud = Loud()
    bound = loud.method
    kind = Loud
    bare = Bare()
    many = Many([1, 2])
    view = {"k": loud}.items()
    try:
        raise Oops("bad", loud)
    except Oops:
        pass
    try:
        raise ValueError(loud)
    except ValueError:
        pass
    raise Oops("final")
"""


@pytest.mark.parametrize("backend", BACKENDS)
def test_describing_what_the_program_holds_and_raises_runs_none_of_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    called: list[str] = []
    log = types.ModuleType("probe_log")
    vars(log).update(called=called, armed=False)
    monkeypatch.setitem(sys.modules, "probe_log", log)
    trace = record(program(tmp_path, PROBES), "run()", backend=backend)
    assert called == []
    loud = "<__runreel__.Loud object>"
    texts = trace["exceptions"]["text"]
    raised = [texts[state["x"]] for state in states(trace) if state["ev"] == "exception"]
    assert raised == [f"Oops('bad', {loud})", f"ValueError({loud})", "Oops('final')"]
    assert trace["error"] == {"text": "Oops('final')", "x": 2}
    last = states(trace)[-1]
    shown = {
        name: last["heap"][value["ref"]]
        for name, value in last["stack"][-1]["locals"].items()
        if isinstance(value, dict)
    }
    assert {name: obj.get("v") for name, obj in shown.items() if obj["t"] == "repr"} == {
        "bound": f"<bound method Loud.method of {loud}>",
        "kind": "<class '__runreel__.Loud'>",
        "bare": "<__runreel__.Bare object>",
        "view": f"dict_items([('k', {loud})])",
    }
    assert (shown["many"]["cls"], shown["many"].get("items")) == ("Many", [1, 2])


@pytest.mark.parametrize("backend", BACKENDS)
def test_classes_with_their_own_len_or_iter_are_recorded(tmp_path: Path, backend: Backend) -> None:
    """A linked list class with its own __len__ and __iter__ is read through its fields,
    never by calling them; it used to end the run with StopIteration after two steps. So
    is an object made through a generic alias, which keeps the alias in __orig_class__."""
    path = program(
        tmp_path,
        "from typing import Generic, TypeVar\n\nT = TypeVar('T')\n\n"
        "class Node:\n    def __init__(self, val, next=None):\n"
        "        self.val = val\n        self.next = next\n\n"
        "class LinkedList:\n    def __init__(self):\n        self.head = None\n\n"
        "    def push(self, val):\n        self.head = Node(val, self.head)\n\n"
        "    def __len__(self):\n        raise RuntimeError('len ran')\n\n"
        "    def __iter__(self):\n        raise RuntimeError('iter ran')\n\n"
        "    def keys(self):\n        raise RuntimeError('keys ran')\n\n"
        "class Box(Generic[T]):\n    def __init__(self, item):\n        self.item = item\n\n"
        "def demo():\n    items = LinkedList()\n    items.push(1)\n    items.push(2)\n"
        "    box = Box[int](items.head.val)\n    return box.item\n",
    )
    trace = record(path, "demo()", backend=backend)
    assert trace["result"] == 2 and "error" not in trace
    lists = [obj for s in states(trace) for obj in s["heap"].values() if obj["cls"] == "LinkedList"]
    assert lists and all(obj["t"] == "obj" for obj in lists)
    assert any("head" in obj.get("fields", {}) for obj in lists)  # read through its fields


@pytest.mark.parametrize("backend", BACKENDS)
def test_what_the_program_changes_in_the_interpreter_is_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    path = program(
        tmp_path,
        "import os, sys, threading\n\ndef mine(*args):\n    return None\n\n"
        "def f():\n    sys.settrace(mine)\n    sys.setprofile(mine)\n"
        "    threading.settrace(mine)\n    threading.setprofile(mine)\n"
        "    os.chdir('elsewhere')\n    return 1\n",
    )

    def interpreter() -> tuple[object, ...]:
        hooks = sys.gettrace(), sys.getprofile(), threading.gettrace(), threading.getprofile()
        return (*hooks, os.getcwd())

    before = interpreter()
    assert record(path, "f()", backend=backend)["result"] == 1
    assert interpreter() == before


class _NeverKept(dict[int, Any]):
    def __setitem__(self, key: int, value: Any) -> None:
        pass


class _Rebuilding(tracer._RecorderV2):
    """Sends every frame afresh at every step, as the recorder did before it kept them."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._kept = _NeverKept()


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("name", [*WAITING, "generators.py", "objects.py"])
def test_a_frame_that_hasnt_run_is_sent_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, backend: Backend
) -> None:
    if name in WAITING:
        text, call, options = WAITING[name]
        path = program(tmp_path, text)
    else:
        path, call, options = FIXTURES / "programs" / name, "main()", {}
    kept = record(path, call, backend=backend, **options)
    monkeypatch.setattr(tracer, "_RecorderV2", _Rebuilding)
    assert record(path, call, backend=backend, **options) == kept


def test_a_deep_stack_shares_the_frames_waiting_below(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorders: list[tracer._Recorder] = []

    class Watched(tracer._Recorder):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            recorders.append(self)

    monkeypatch.setattr(tracer, "_Recorder", Watched)
    # Format 1 keeps every state, so they had better share them; format 2 sends each on.
    tracer.record(program(tmp_path, DEEP), "f(40)", schema=1)
    states = recorders[0].states
    deep = [(a, b) for a, b in pairwise(states) if min(len(a["stack"]), len(b["stack"])) > 1]
    shared = sum(a["stack"][0] is b["stack"][0] for a, b in deep)
    assert shared > 0.9 * len(deep)  # the outermost call runs only at the start and the end


def test_records_an_exception(tmp_path: Path) -> None:
    path = program(tmp_path, "def f(a):\n    return a[5]\n")
    trace = record(path, "f([1])")
    assert trace["error"]["text"] == "IndexError: list index out of range"
    assert "result" not in trace
    assert next(s for s in states(trace) if s["ev"] == "exception")["x"] == trace["error"]["x"]


def test_a_file_saved_with_a_byte_order_mark_runs(tmp_path: Path) -> None:
    # Some Windows editors start UTF-8 files with a byte order mark, which Python accepts.
    path = tmp_path / "bom.py"
    path.write_bytes("x = 1\nprint(x)\n".encode("utf-8-sig"))
    trace = record(path)
    assert "error" not in trace
    assert trace["files"][0]["text"] == "x = 1\nprint(x)\n"
    assert [chunk[1] for chunk in trace["stdout"]] == ["1\n"]


def test_captures_printed_text_with_its_step(tmp_path: Path) -> None:
    path = program(tmp_path, "def f():\n    x = 1\n    print('a', x)\n    print('b')\n")
    trace = record(path, "f()")
    lines = [s["line"] for s in states(trace)]
    # Each write comes with the last step before it and the call that made it: f, row 0.
    assert trace["stdout"] == [[lines.index(3), "a 1\n", 0], [lines.index(4), "b\n", 0]]


def test_a_script_runs_as_main_and_hides_imports_and_functions(tmp_path: Path) -> None:
    text = (
        "import math\n\ndef sq(x):\n    return x * x\n\nif __name__ == '__main__':\n    r = sq(3)\n"
    )
    trace = record(program(tmp_path, text))
    last = states(trace)[-1]
    assert trace["run"]["how"] == "script" and trace["run"]["entry"] == ""
    assert last["stack"][0]["fn"] == "<module>"
    assert last["stack"][0]["locals"] == {"r": 9}


def test_ids_survive_python_reusing_addresses(tmp_path: Path) -> None:
    # Each list dies before the next is made, so CPython may hand out the same address again.
    text = "def f():\n    for i in range(3):\n        x = [i]\n        del x\n"
    trace = record(program(tmp_path, text), "f()")
    lists = {oid for s in states(trace) for oid, obj in s["heap"].items() if obj["cls"] == "list"}
    assert len(lists) == 3


def test_the_program_reads_the_given_input(tmp_path: Path) -> None:
    lines = program(tmp_path, "n = int(input())\nm = int(input())\ntotal = n + m\n")
    assert states(record(lines, stdin="3\n4\n"))[-1]["stack"][0]["locals"]["total"] == 7
    fast = program(tmp_path, "import sys\ntotal = sum(map(int, sys.stdin.buffer.read().split()))\n")
    assert states(record(fast, stdin="3 4\n5\n"))[-1]["stack"][0]["locals"]["total"] == 12


def test_without_input_reading_fails_instead_of_waiting(tmp_path: Path) -> None:
    trace = record(program(tmp_path, "x = input()\n"))
    assert trace["error"]["text"] == "EOFError: EOF when reading a line"


def test_the_input_is_on_file_descriptor_0_too(tmp_path: Path) -> None:
    # Contest idioms that read file descriptor 0 itself rather than through sys.stdin.
    text = (
        "import os, sys\n"
        "fd = sys.stdin.fileno()\n"
        "head = os.read(0, 2).decode()\n"
        "total = int(head) + sum(map(int, open(0).read().split()))\n"
    )
    trace = record(program(tmp_path, text), stdin="3 4\n5\n")
    assert states(trace)[-1]["stack"][0]["locals"] == {"fd": 0, "head": "3 ", "total": 12}


def test_without_input_file_descriptor_0_is_empty_rather_than_the_terminal(tmp_path: Path) -> None:
    # A pipe with something typed into it stands in for the terminal: the program mustn't
    # read it, and afterwards file descriptor 0 is runreel's own again. The pipe's other end is
    # closed, so a read that finds it empty ends instead of waiting.
    read, write = os.pipe()
    os.write(write, b"typed\n")
    os.close(write)
    held = os.dup(0)
    os.dup2(read, 0)
    try:
        trace = record(program(tmp_path, "import os\ngot = os.read(0, 10).decode()\n"))
        left = os.read(0, 10)
    finally:
        os.dup2(held, 0)
        os.close(held)
        os.close(read)
    assert states(trace)[-1]["stack"][0]["locals"] == {"got": ""}
    assert left == b"typed\n"


def test_bytes_written_to_stdout_buffer_are_kept_with_the_printed_text(tmp_path: Path) -> None:
    text = (
        "import sys\n"
        "sys.stdout.write('total')\n"
        "e = 'é'.encode()\n"
        "sys.stdout.buffer.write(b' = 7' + e[:1])  # a character split between two writes\n"
        "sys.stdout.buffer.write(e[1:] + b'\\n')\n"
        "sys.stdout.buffer.flush()\n"
    )
    trace = record(program(tmp_path, text))
    assert output(trace) == "total = 7é\n"


def test_recording_the_same_program_twice_gives_the_same_trace(tmp_path: Path) -> None:
    # A lambda and a generator kept in variables: their printed forms would otherwise carry
    # memory addresses, which change from run to run.
    text = (
        "def make():\n"
        "    return lambda x: x + 1\n"
        "\n"
        "def numbers():\n"
        "    yield 1\n"
        "\n"
        "def main():\n"
        "    add = make()\n"
        "    gen = numbers()\n"
        "    first = next(gen)\n"
        "    return add(first)\n"
    )
    path = program(tmp_path, text)
    first, second = dumps(record(path, "main()")), dumps(record(path, "main()"))
    assert " at 0x" not in first
    assert "<function make.<locals>.<lambda>>" in first and "<generator object numbers>" in first
    assert first == second
