"""Command-line entry point for `runreel`."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from runreel import __version__
from runreel.reel import write_reel
from runreel.trace import (
    MAX_STEPS,
    TIMEOUT,
    ExitedWhileLoading,
    Names,
    Trace,
    TraceV2,
    record,
    state_at,
)

RUN_HELP = """\
Run FILE, record every step and write the reel: one HTML file that opens offline.

This executes FILE's code on your machine, with your permissions, exactly as running it
yourself would. Only run code you trust.

After the step limit the program keeps running unrecorded until it ends or hits the time
limit. Ctrl+C stops it too, and the reel is still written.

Arguments after -- go to the program: runreel run app.py -- --n 5 runs it the way
python app.py --n 5 would.
"""
CALL_HINT = (
    "With --call the file is loaded first, untraced, so it should only define functions;"
    ' put the code that runs the program under `if __name__ == "__main__":`'
)


def build_parser() -> argparse.ArgumentParser:
    # Options must be spelt out in full: otherwise a program's own option, such as --n 5, would
    # pass for an abbreviation of one of runreel's (--no-mark).
    parser = argparse.ArgumentParser(
        prog="runreel",
        description="Turn an algorithm into an interactive step-through reel.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    run = commands.add_parser(
        "run",
        help="run a Python file and write its reel",
        description=RUN_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    run.add_argument("file", type=Path, help="Python file to run")
    run.add_argument("args", nargs="*", metavar="ARGS", help="arguments for the program, after --")
    run.add_argument(
        "--call",
        help='expression to trace, e.g. "dijkstra(G, 0)"; without it FILE runs as a script',
    )
    run.add_argument("--stdin", type=Path, metavar="FILE", help="file to give the program as input")
    run.add_argument(
        "--lines",
        type=parse_lines,
        metavar="RANGES",
        help="record only these lines, and the calls and returns, e.g. 12-30 or 12-30,40",
    )
    run.add_argument(
        "--max-steps",
        type=positive,
        default=MAX_STEPS,
        metavar="N",
        help=f"stop recording after N steps (default: {MAX_STEPS})",
    )
    run.add_argument(
        "--timeout",
        type=seconds,
        default=TIMEOUT,
        metavar="SECONDS",
        help=f"stop the program once it has run for SECONDS (default: {TIMEOUT:g}; 0: no limit)",
    )
    run.add_argument("--out", type=Path, help="reel to write (default: FILE with .reel.html)")
    run.add_argument("--open", action="store_true", help="open the reel in your browser")
    run.add_argument("--no-mark", action="store_true", help='hide the "made with RunReel" link')
    # Trace format 1, which RunReel wrote before format 2 (SPEC.md §5b), is kept but hidden.
    run.add_argument("--format", type=int, choices=(1, 2), default=2, help=argparse.SUPPRESS)
    return parser


def parse_lines(spec: str) -> tuple[tuple[int, int], ...]:
    """Line ranges like "12-30,40" as (first, last) pairs."""
    ranges: list[tuple[int, int]] = []
    try:
        for part in spec.split(","):
            first, dash, last = part.strip().partition("-")
            start, end = int(first), int(last if dash else first)
            if start < 1 or end < start:
                raise ValueError
            ranges.append((start, end))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a line range: {spec!r} (try 12-30,40)") from None
    return tuple(ranges)


def lines_in(ranges: tuple[tuple[int, int], ...], file: Path) -> frozenset[int]:
    """The line numbers in ranges that file has, so a range like 1-99999999999 stays small."""
    total = len(file.read_text(encoding="utf-8").splitlines())
    return frozenset(n for start, end in ranges for n in range(start, min(end, total) + 1))


def positive(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be a whole number of at least 1: {text!r}")
    return n


def seconds(text: str) -> float:
    try:
        n = float(text)
    except ValueError:
        n = -1
    if not n >= 0:  # also refuses nan
        raise argparse.ArgumentTypeError(f"must be a number of seconds, 0 or more: {text!r}")
    return n


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    words = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first -- is the program's, so it's split off before parsing. Left to
    # argparse, Python 3.10 and 3.11 refuse it when an option comes between FILE and --.
    program: list[str] = []
    if "--" in words:
        cut = words.index("--")
        words, program = words[:cut], words[cut + 1 :]
    args, unknown = parser.parse_known_args(words)
    if unknown:
        tip = hint(words, unknown, program, args)
        parser.error(f"unrecognized arguments: {' '.join(unknown)}{tip}")
    if args.command is None:
        parser.print_help()
        return 0
    args.args = [*args.args, *program]
    try:
        return run(args)
    except KeyboardInterrupt:  # Ctrl+C before or after the run, e.g. while writing the reel
        print("runreel: interrupted", file=sys.stderr)
        return 130


def hint(words: list[str], unknown: list[str], program: list[str], args: argparse.Namespace) -> str:
    """How to give unrecognized arguments to the program instead: the same command with -- put
    before the first of them, when that comes after FILE, quoted for the shell in use: cmd or
    PowerShell on Windows, a POSIX shell elsewhere."""
    if args.command != "run":
        return ""
    at = words.index(unknown[0])
    if not any(Path(word) == args.file for word in words[:at]):
        return "; arguments for the program go after FILE and --"
    command = ["runreel", *words[:at], "--", *words[at:], *program]
    example = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    return f"; if they're for the program, put them after --: {example}"


def run(args: argparse.Namespace) -> int:
    """Record the file, write the reel and print a one-line summary that agents can read."""
    file: Path = args.file
    out: Path = args.out or file.with_suffix(".reel.html")
    for kept, what in ((file, "the program itself"), (args.stdin, "the program's input")):
        if kept is not None and same_file(out, kept):
            return fail(f"--out {out} would overwrite {what}; give the reel another name")
    target = out.absolute()  # fixed now, in case the program changes the working directory
    stdin = ""
    if args.stdin:
        try:
            stdin = args.stdin.read_text(encoding="utf-8")
        except OSError as error:
            return fail(f"can't read {args.stdin}: {error.strerror or error}")
        except UnicodeDecodeError:
            return fail(f"can't read {args.stdin}: it isn't UTF-8 text")
    try:
        lines = None if args.lines is None else lines_in(args.lines, file)
        schema: int = args.format
        trace = record(
            file,
            args.call,
            lines=lines,
            max_steps=args.max_steps,
            args=args.args,
            stdin=stdin,
            timeout=args.timeout or None,
            schema=schema,
        )
    except OSError as error:
        return fail(f"can't read {error.filename or file}: {error.strerror or error}")
    except UnicodeDecodeError:
        return fail(f"can't read {file}: it isn't UTF-8 text")
    except SyntaxError as error:
        return fail(f"{file} doesn't compile: {error.msg} (line {error.lineno})")
    except ExitedWhileLoading as error:
        return fail(f"{file} {error}. {CALL_HINT}")
    except Exception as error:  # raised while loading the file, before the traced call
        return fail(f"{file} failed while loading: {type(error).__name__}: {error}")
    if not trace["steps"] and "stopped" in trace:
        message = f"{file} was {stopped(trace, args.timeout)} before any step was recorded"
        return fail(f"{message}. {CALL_HINT}" if args.call else message)
    if not trace["steps"]:  # an empty reel would only puzzle, so say why there's nothing to show
        if "error" in trace:
            failure = error_text(trace)
            return fail(f"{args.call or file} failed before any of its code ran: {failure}")
        if lines is not None:
            return fail("no step was recorded: none of the lines given with --lines ran")
        if args.call:
            return fail(
                f"no step was recorded: {args.call} ran none of {file}'s own code;"
                " call one of the functions it defines"
            )
        return fail(f"no step was recorded: {file} has no code to run")
    ended = "error" not in trace and "stopped" not in trace
    if lines is not None and ended and not any(step["line"] in lines for step in trace["steps"]):
        # Format 2 keeps calls and returns on any line, so the lines asked for may never have run.
        return fail("no step was recorded: none of the lines given with --lines ran")
    try:
        write_reel(trace, target, mark=not args.no_mark)
    except FileNotFoundError as error:
        return fail(str(error))
    except OSError as error:
        return fail(f"can't write {out}: {error.strerror or error}")
    print(summary(trace, out, args.timeout))
    if args.open:
        webbrowser.open(target.resolve().as_uri())
    return 0


def fail(message: str) -> int:
    print(f"runreel: {message}", file=sys.stderr)
    return 1


def same_file(a: Path, b: Path) -> bool:
    """Whether a and b name the same existing file, however each is spelt."""
    try:
        return a.samefile(b)
    except OSError:  # one of them doesn't exist
        return False


def summary(trace: Trace | TraceV2, out: Path, timeout: float | None = None) -> str:
    """E.g. "reel: dijkstra.reel.html (29 KB) · 63 steps · result {0: 0, 1: 3}"."""
    steps = trace["steps"]
    count = len(steps)
    parts = [
        f"reel: {out} ({max(out.stat().st_size // 1024, 1)} KB)",
        f"{count} step{'s' if count != 1 else ''}",
    ]
    truncated = trace.get("truncated")
    if truncated == "calls":
        parts[-1] += " (truncated at the call limit)"
    elif truncated:
        parts[-1] += " (truncated: raise --max-steps to see more)"
    if "stopped" in trace:
        parts.append(stopped(trace, timeout))
        if trace["stopped"] == "timeout":
            parts[-1] += " (raise --timeout to let it run longer)"
    if "error" in trace:
        parts.append(f"error {error_text(trace)}")
    elif "result" in trace:
        names = Names(trace) if trace["schema"] == 2 else None
        heap = state_at(steps, len(steps) - 1, names)["heap"] if steps else {}
        parts.append(f"result {describe(trace['result'], heap)}")
    printed = sum(chunk[1].count("\n") for chunk in trace.get("stdout", []))
    if printed:
        parts.append(f"printed {printed} line{'s' if printed != 1 else ''}")
    return " · ".join(parts)


def error_text(trace: Trace | TraceV2) -> str:
    """The trace's error as Python prints it, e.g. "KeyError: 'missing'"."""
    error = trace["error"]
    return error["text"] if isinstance(error, dict) else error


def stopped(trace: Trace | TraceV2, timeout: float | None) -> str:
    """How the program was stopped, e.g. "stopped at the 60 s time limit"."""
    if trace.get("stopped") == "interrupt":
        return "stopped by Ctrl+C"
    return f"stopped at the {timeout:g} s time limit" if timeout else "stopped at the time limit"


def describe(value: Any, heap: dict[int, Any], depth: int = 0) -> str:
    """A short Python-like rendering of a trace value."""
    text = _describe(value, heap, depth)
    return text if len(text) <= 80 else text[:79] + "…"


def _describe(value: Any, heap: dict[int, Any], depth: int) -> str:
    if not isinstance(value, dict):
        return repr(value)
    if "inf" in value:
        return "inf" if value["inf"] == 1 else "-inf"
    if "nan" in value:
        return "nan"
    if "bigint" in value:
        return str(value["bigint"])
    if "float" in value:
        return str(value["float"])
    obj = heap.get(value.get("ref", -1))
    if obj is None or depth > 2:  # a format 2 label may still carry the printed form
        return str(value.get("p", "…"))
    if obj["t"] == "repr":
        return str(obj["v"])
    if obj["t"] == "obj":
        fields = ", ".join(f"{k}={_describe(v, heap, depth + 1)}" for k, v in obj["fields"].items())
        return f"{obj['cls']}({fields})"
    more = ", …" if obj.get("more") else ""
    if obj["t"] == "map":
        pairs = (
            f"{_describe(k, heap, depth + 1)}: {_describe(v, heap, depth + 1)}"
            for k, v in obj["items"]
        )
        return "{" + ", ".join(pairs) + more + "}"
    items = ", ".join(_describe(v, heap, depth + 1) for v in obj["items"])
    if obj["cls"] == "tuple":
        return f"({items}{',' if len(obj['items']) == 1 else ''}{more})"
    if obj["cls"] in ("set", "frozenset"):
        return "{" + items + more + "}"
    return f"[{items}{more}]"
