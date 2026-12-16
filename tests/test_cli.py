from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import runreel.reel
import runreel.trace.tracer
from runreel import __version__
from runreel.cli import lines_in, main, parse_lines

ROOT = Path(__file__).parent.parent
STUB = "window.RunReelPlayer={mount(){}};"
# The CLI in a Python of its own, for the tests that send signals, with the same stub player.
CLI = (
    f"import sys, runreel.reel; runreel.reel.player_js = lambda: {STUB!r}; "
    "from runreel.cli import main; sys.exit(main(sys.argv[1:]))"
)
posix = pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="needs POSIX signals")


@pytest.fixture(autouse=True)
def stub_player(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests check the CLI, so they don't need the built player."""
    monkeypatch.setattr(runreel.reel, "player_js", lambda: STUB)


def embedded_trace(page: Path) -> dict[str, object]:
    match = re.search(r'id="runreel-trace">(.*?)</script>', page.read_text(encoding="utf-8"), re.S)
    assert match
    data: dict[str, object] = json.loads(match.group(1))
    return data


def test_version_flag_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"runreel {__version__}"


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "usage: runreel" in capsys.readouterr().out


def test_spec_acceptance_one_writes_the_reel_next_to_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # SPEC §10, stage 0, acceptance 1: runreel run examples/dijkstra.py --call "dijkstra(G, 0)"
    examples = tmp_path / "examples"
    examples.mkdir()
    shutil.copy(ROOT / "examples" / "dijkstra.py", examples)
    assert main(["run", str(examples / "dijkstra.py"), "--call", "dijkstra(G, 0)"]) == 0
    reel = examples / "dijkstra.reel.html"
    trace = embedded_trace(reel)
    steps = 60 if sys.version_info >= (3, 12) else 63  # 3.12+ runs the dict comprehension inline
    assert len(trace["steps"]) == steps  # type: ignore[arg-type]
    out = capsys.readouterr().out
    assert out.startswith(f"reel: {reel} (")
    assert f"{steps} steps · result {{0: 0, 1: 3, 2: 1, 3: 4}}" in out


def test_script_with_input_lines_and_no_mark(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "sum.py"
    script.write_text(
        "n = int(input())\ntotal = 0\nfor i in range(n):\n    total += i\nprint(total)\n"
    )
    data = tmp_path / "in.txt"
    data.write_text("4\n")
    out = tmp_path / "r.html"
    args = [
        "run",
        str(script),
        "--stdin",
        str(data),
        "--lines",
        "3-4",
        "--out",
        str(out),
        "--no-mark",
        "--format",
        "2",
    ]
    assert main(args) == 0
    trace = embedded_trace(out)
    steps: Any = trace["steps"]
    # Line steps only on the lines asked for, but every call and return: of the script itself.
    assert {step["line"] for step in steps if step["ev"] == "line"} == {3, 4}
    assert [steps[0]["ev"], steps[-1]["ev"]] == ["call", "return"]
    assert trace["stdout"] == [[len(steps) - 2, "6\n", 0]]  # printed before the return
    assert '{"mark": false}' in out.read_text(encoding="utf-8")
    assert "printed 1 line" in capsys.readouterr().out


def test_an_error_in_the_program_still_writes_the_reel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "bad.py"
    script.write_text("def f(a):\n    return a[3]\n")
    assert main(["run", str(script), "--call", "f([1])"]) == 0
    assert (tmp_path / "bad.reel.html").exists()
    assert "error IndexError: list index out of range" in capsys.readouterr().out


def test_a_program_that_changes_folder_still_gets_its_reel_next_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "moves.py").write_text("import os\nos.chdir('elsewhere')\nx = 1\n")
    monkeypatch.chdir(tmp_path)
    assert main(["run", "moves.py"]) == 0
    assert (tmp_path / "moves.reel.html").exists()
    assert not (tmp_path / "elsewhere" / "moves.reel.html").exists()
    assert "reel: moves.reel.html" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("words", "program_gets"),
    [
        (["FILE", "--", "--n", "5"], ["--n", "5"]),
        # An option between FILE and --: before Python 3.12, argparse refused what followed.
        (["FILE", "--max-steps", "50", "--", "--n", "5"], ["--n", "5"]),
        (["--max-steps", "50", "FILE", "--", "--n", "5"], ["--n", "5"]),
        (["FILE", "x", "--", "y"], ["x", "y"]),
        (["FILE", "--", "a", "--", "b"], ["a", "--", "b"]),  # only the first -- is runreel's
    ],
)
def test_arguments_after_a_double_dash_go_to_the_program(
    tmp_path: Path, words: list[str], program_gets: list[str]
) -> None:
    script = tmp_path / "args.py"
    script.write_text("import sys\nprint(sys.argv[1:])\n")
    assert main(["run", *(str(script) if word == "FILE" else word for word in words)]) == 0
    stdout = embedded_trace(tmp_path / "args.reel.html")["stdout"]
    assert isinstance(stdout, list) and [chunk[1] for chunk in stdout] == [f"{program_gets}\n"]


def test_a_program_option_before_the_double_dash_is_refused_with_a_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "my args.py"  # a space, so the command it suggests must quote the path
    script.write_text("import sys\nprint(sys.argv[1:])\n")
    with pytest.raises(SystemExit) as exc:
        main(["run", str(script), "--n", "5"])  # once taken for --no-mark, as an abbreviation
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "unrecognized arguments: --n" in err
    quoted = f'"{script}"' if os.name == "nt" else shlex.quote(str(script))  # as each shell needs
    assert f"put them after --: runreel run {quoted} -- --n 5\n" in err
    assert not script.with_suffix(".reel.html").exists()


def test_truncation_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = tmp_path / "loop.py"
    script.write_text("n = 0\nwhile n < 100:\n    n += 1\n")
    assert main(["run", str(script), "--max-steps", "5"]) == 0
    assert "5 steps (truncated: raise --max-steps to see more)" in capsys.readouterr().out


@posix
def test_a_run_stopped_at_the_time_limit_still_writes_the_reel(tmp_path: Path) -> None:
    script = tmp_path / "spin.py"
    script.write_text("n = 0\nwhile True:\n    n += 1\n")
    done = subprocess.run(
        [sys.executable, "-c", CLI, "run", str(script), "--timeout", "0.3", "--max-steps", "1000"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    truncated = "1000 steps (truncated: raise --max-steps to see more)"
    stopped = "stopped at the 0.3 s time limit (raise --timeout to let it run longer)"
    assert f"{truncated} · {stopped}" in done.stdout
    assert embedded_trace(tmp_path / "spin.reel.html")["stopped"] == "timeout"


@posix
def test_ctrl_c_stops_the_program_and_still_writes_the_reel(tmp_path: Path) -> None:
    started = tmp_path / "started"
    script = tmp_path / "spin.py"
    script.write_text(f"open({str(started)!r}, 'w').close()\nn = 0\nwhile True:\n    n += 1\n")
    child = subprocess.Popen(
        [sys.executable, "-c", CLI, "run", str(script), "--timeout", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        give_up = time.monotonic() + 30
        while not started.exists() and child.poll() is None and time.monotonic() < give_up:
            time.sleep(0.01)
        time.sleep(0.2)  # well into the loop
        child.send_signal(signal.SIGINT)  # what Ctrl+C in the terminal sends
        out, err = child.communicate(timeout=30)
    finally:
        child.kill()
    assert child.returncode == 0, err
    assert "stopped by Ctrl+C" in out
    assert embedded_trace(tmp_path / "spin.reel.html")["stopped"] == "interrupt"


@posix
def test_a_file_that_never_finishes_loading_exits_with_1(tmp_path: Path) -> None:
    script = tmp_path / "busy.py"
    script.write_text("while True:\n    pass\n\ndef f():\n    return 1\n")
    done = subprocess.run(
        [sys.executable, "-c", CLI, "run", str(script), "--call", "f()", "--timeout", "0.3"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 1
    message = "stopped at the 0.3 s time limit before any step was recorded. With --call"
    assert message in done.stderr
    assert not (tmp_path / "busy.reel.html").exists()


def test_ctrl_c_outside_the_run_exits_with_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("runreel.cli.write_reel", interrupted)
    script = tmp_path / "x.py"
    script.write_text("x = 1\n")
    assert main(["run", str(script)]) == 130
    assert "runreel: interrupted" in capsys.readouterr().err


def test_open_shows_the_reel_in_the_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    script = tmp_path / "x.py"
    script.write_text("x = 1\n")
    assert main(["run", str(script), "--open"]) == 0
    assert opened == [(tmp_path / "x.reel.html").resolve().as_uri()]


@pytest.mark.parametrize(
    ("given", "what"),
    [
        ("p.py", "the program itself"),
        ("./p.py", "the program itself"),  # the same file, spelt another way
        ("in.txt", "the program's input"),
    ],
)
def test_out_wont_overwrite_the_program_or_its_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: str,
    what: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "p.py"
    script.write_text("x = input()\n")
    data = tmp_path / "in.txt"
    data.write_text("hi\n")
    assert main(["run", str(script), "--stdin", str(data), "--out", given]) == 1
    assert f"--out {Path(given)} would overwrite {what}" in capsys.readouterr().err
    assert script.read_text() == "x = input()\n"
    assert data.read_text() == "hi\n"


def test_one_step_is_counted_in_the_singular(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "loop.py"
    script.write_text("n = 0\nwhile n < 100:\n    n += 1\n")
    assert main(["run", str(script), "--max-steps", "1"]) == 0
    assert " · 1 step (truncated" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "can't read"),
        ("def f(:\n", "doesn't compile: "),
        ("raise ValueError('boom')\n", "failed while loading: ValueError: boom"),
        ("import sys\nsys.exit(3)\n", "exited while loading (sys.exit(3)). With --call"),
    ],
)
def test_files_that_cant_run_exit_with_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str | None, message: str
) -> None:
    script = tmp_path / "p.py"
    if text is not None:
        script.write_text(text)
    assert main(["run", str(script), "--call", "f()"]) == 1
    assert message in capsys.readouterr().err


def test_a_missing_player_exits_with_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing() -> str:
        raise FileNotFoundError("the player isn't built yet; run `make build`")

    monkeypatch.setattr(runreel.reel, "player_js", missing)
    script = tmp_path / "x.py"
    script.write_text("x = 1\n")
    assert main(["run", str(script)]) == 1
    assert "make build" in capsys.readouterr().err


def test_line_ranges(tmp_path: Path) -> None:
    assert parse_lines("3") == ((3, 3),)
    assert parse_lines("12-14,20") == ((12, 14), (20, 20))
    for bad in ["", "x", "5-3", "0-2", "1-"]:
        with pytest.raises(Exception, match="not a line range"):
            parse_lines(bad)
    script = tmp_path / "x.py"
    script.write_text("a = 1\nb = 2\nc = 3\n")
    # Only the lines the file has: a huge range doesn't build billions of numbers.
    assert lines_in(parse_lines("2-99999999999"), script) == {2, 3}


def test_format_2_is_written_unless_format_1_is_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "f.py"
    script.write_text(
        "def g():\n    return 1\n\n\n"
        'def f(a):\n    print("in f")\n    return [a, a] if g() else 0\n'
    )
    assert main(["run", str(script), "--call", "f(2)", "--format", "1"]) == 0
    assert embedded_trace(script.with_suffix(".reel.html"))["schema"] == 1
    assert "7 steps · result [2, 2] · printed 1 line" in capsys.readouterr().out
    assert main(["run", str(script), "--call", "f(2)"]) == 0
    trace = embedded_trace(script.with_suffix(".reel.html"))
    assert trace["schema"] == 2 and trace["stdout"] == [[1, "in f\n", 0]]
    assert "7 steps · result [2, 2] · printed 1 line" in capsys.readouterr().out
    monkeypatch.setattr(runreel.trace.tracer, "MAX_CALLS", 1)
    assert main(["run", str(script), "--call", "f(2)"]) == 0
    # The result is shown from its label: recording stopped before f returned it.
    assert "3 steps (truncated at the call limit) · result [2, 2]" in capsys.readouterr().out
    assert main(["run", str(script), "--call", "nothing()"]) == 1
    error = "nothing() failed before any of its code ran: NameError: name 'nothing' is not defined"
    assert error in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--call", "len([1, 2])"], "len([1, 2]) ran none of"),
        (["--call", "nope()"], "nope() failed before any of its code ran: NameError"),
        (["--call", "f()", "--lines", "9"], "none of the lines given with --lines ran"),
        # Line 3 never runs, though the call and return of f are kept.
        (["--call", "f()", "--lines", "3"], "none of the lines given with --lines ran"),
    ],
)
def test_a_run_with_no_steps_says_why_instead_of_writing_an_empty_reel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    script = tmp_path / "f.py"
    script.write_text("def f(x=0):\n    if x:\n        return 0\n    return 1\n")
    assert main(["run", str(script), *args]) == 1
    assert message in capsys.readouterr().err
    assert not script.with_suffix(".reel.html").exists()


def test_stdin_that_cant_be_read_is_named_in_the_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "f.py"
    script.write_text("x = input()\n")
    data = tmp_path / "input.bin"
    data.write_bytes(b"\xff\xfe")
    assert main(["run", str(script), "--stdin", str(data)]) == 1
    assert f"can't read {data}: it isn't UTF-8 text" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--lines", "a"],
        ["--max-steps", "0"],
        ["--timeout", "-1"],
        ["--timeout", "soon"],
        ["--timeout", "nan"],
        ["--max", "5"],  # options are spelt out in full, so a program's can't pass for one
    ],
)
def test_bad_arguments_exit_with_2(tmp_path: Path, args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["run", str(tmp_path / "x.py"), *args])
    assert exc.value.code == 2
