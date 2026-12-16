import { describe, expect, it } from "vitest";

import { stateAt, type Step } from "../src/core/trace";
import { formatValue } from "../src/view/format";
import {
  actionForKey,
  endNote,
  errorText,
  exceptionText,
  firstSteps,
  hashForStep,
  limitOf,
  moveMs,
  namesFor,
  printedBy,
  sourceOf,
  SPEEDS,
  stepFromHash,
  stepMs,
  stepNotes,
  type TraceV1,
  type TraceV2,
} from "../src/ui/model";
import v2Sample from "../../tests/fixtures/v2/sample-trace.json";

describe("player model", () => {
  it("finds the first step that runs each line", () => {
    const steps = [3, 4, 3, 5].map((line, i) => ({ ev: "line", line, ...(i === 0 ? { key: true } : {}) })) as Step[];
    expect([...firstSteps(steps)]).toEqual([[3, 0], [4, 1], [5, 3]]);
  });

  it("shows only what was printed up to the current step", () => {
    const out: [number, string][] = [[1, "a\n"], [4, "b\n"]];
    expect(printedBy(out, 0)).toBe("");
    expect(printedBy(out, 3)).toBe("a\n");
    expect(printedBy(out, 4)).toBe("a\nb\n");
    expect(printedBy(undefined, 9)).toBe("");
  });

  it("says how a run that ended early was stopped", () => {
    const trace = (extra: Partial<TraceV1>): TraceV1 => ({
      schema: 1, language: "python", source: { file: "a.py", text: "", entry: "" }, steps: [], ...extra,
    });
    expect(endNote(trace({}))).toBe("");
    expect(endNote(trace({ truncated: true }))).toBe("The run went on past the step limit; only the first steps were recorded.");
    expect(endNote(trace({ stopped: "timeout" }))).toBe("The run was stopped here, at the time limit.");
    expect(endNote(trace({ stopped: "interrupt" }))).toBe("The run was stopped here, with Ctrl+C.");
    expect(endNote(trace({ truncated: true, stopped: "timeout" }))).toBe(
      "The run went on past the step limit, so only the first steps were recorded, and it was stopped at the time limit.",
    );
  });

  it("names the limit that cut a format 2 run short", () => {
    const cut = (truncated?: NonNullable<TraceV2["truncated"]>, stopped?: TraceV2["stopped"]): TraceV2 => ({
      ...(v2Sample as unknown as TraceV2), ...(truncated ? { truncated } : {}), ...(stopped ? { stopped } : {}),
    });
    expect(endNote(cut("steps"))).toBe("The run went on past the step limit; only the first steps were recorded.");
    expect(endNote(cut("calls"))).toBe("The run went on past the call limit; only the first steps were recorded.");
    expect(endNote(cut("size"))).toBe("The run went on past the size cap; only the first steps were recorded.");
    expect(endNote(cut("lines", "interrupt"))).toBe(
      "The run went on past the step limit, so after it only its calls were recorded, and it was stopped with Ctrl+C.",
    );
    expect([limitOf(cut()), limitOf(cut("calls"))]).toEqual(["", "the call limit"]);
  });

  it("reads a format 2 trace's file, exceptions and error from its tables", () => {
    const v2 = v2Sample as unknown as TraceV2;
    const names = namesFor(v2);
    expect(sourceOf(v2)).toEqual({ file: "sample.py", text: v2.files[0]!.text, entry: "demo('s3cret')" });
    expect(exceptionText(v2, stateAt(v2.steps, 12, names))).toBe("KeyError: 'late'");
    expect(exceptionText(v2, stateAt(v2.steps, 25, names))).toBe("ValueError: empty");
    const fromArgs: TraceV2 = { ...v2, exceptions: { ...v2.exceptions, text: ["Oops('x', 3)", "empty"], fl: [8, 0] } };
    expect(exceptionText(fromArgs, stateAt(v2.steps, 12, names))).toBe("Oops('x', 3)"); // its own __str__ never ran
    expect(errorText(v2)).toBe("");
    expect(errorText({ ...v2, error: { text: "ValueError: empty", x: 1 } })).toBe("ValueError: empty");
    const v1: TraceV1 = { schema: 1, language: "python", source: { file: "a.py", text: "x = 1", entry: "" }, steps: [], error: "boom" };
    expect([sourceOf(v1), namesFor(v1), errorText(v1)]).toEqual([v1.source, undefined, "boom"]);
  });

  it("words what a step did and, at the last step, how the run ended", () => {
    const v2 = v2Sample as unknown as TraceV2;
    const names = namesFor(v2);
    const last = v2.steps.length - 1;
    const notes = (n: number, trace = v2) => stepNotes(trace, stateAt(v2.steps, n, names), n === last);
    expect(notes(9)).toEqual([]); // a line step
    expect(notes(10)).toEqual([{ text: "↩ yields 0", error: false }]);
    expect(notes(12)).toEqual([{ text: "⚠ KeyError: 'late'", error: true }]);
    expect(notes(21)).toEqual([{ text: "↩ returns None", error: false }]);
    expect(notes(last)).toEqual([{ text: "↩ leaves because of ValueError: empty", error: true }]);
    const ended: TraceV2 = { ...v2, error: { text: "ValueError: empty", x: 1 }, stopped: "timeout" };
    expect(notes(last, ended).slice(1)).toEqual([
      { text: "The run ended with ValueError: empty", error: true },
      { text: "The run was stopped here, at the time limit.", error: false },
    ]);
    expect(notes(21, ended)).toEqual([{ text: "↩ returns None", error: false }]); // not the last step
  });

  it("shows a masked secret as dots, and a tag from a newer format as ?", () => {
    expect([formatValue({ masked: 1 }, {}), formatValue({ newer: 1 } as never, {})]).toEqual(["••••", "?"]);
  });

  it("shows only the spans that ran of a file kept in parts, on their own lines", () => {
    const v2 = v2Sample as unknown as TraceV2;
    const parted: TraceV2 = { ...v2, files: [{ path: "lib.py", parts: [[2, "def f():\n    return 1"], [5, "def g():"]] }] };
    expect(sourceOf(parted).text.split("\n")).toEqual(["", "def f():", "    return 1", "", "def g():"]);
  });

  it("slows the moves down with the playback, so 0.1× is slow motion", () => {
    expect(SPEEDS).toEqual([0.1, 0.2, 0.5, 1, 2, 4, 8]);
    expect(SPEEDS.map(stepMs)).toEqual([5000, 2500, 1000, 500, 250, 125, 62.5]);
    expect(SPEEDS.map(moveMs)).toEqual([2600, 1300, 520, 260, 260, 260, 260]);
    for (const speed of SPEEDS.filter((s) => s <= 1)) expect(moveMs(speed)).toBeLessThan(stepMs(speed));
  });

  it("reads #step=n links from 1, as the counter counts, and keeps them in range", () => {
    expect(stepFromHash("#step=12", 50)).toBe(11);
    expect(stepFromHash("#step=1", 50)).toBe(0);
    expect(stepFromHash("#step=0", 50)).toBe(0);
    expect(stepFromHash("#step=99", 50)).toBe(49);
    expect(stepFromHash("", 50)).toBe(0);
    expect(stepFromHash("#other", 50)).toBe(0);
  });

  it("writes the link a step's counter number opens", () => {
    expect(hashForStep(0)).toBe("#step=1");
    expect(hashForStep(11)).toBe("#step=12");
    for (const n of [0, 5, 49]) expect(stepFromHash(hashForStep(n), 50)).toBe(n);
  });

  it("maps the keyboard shortcuts", () => {
    expect([" ", "ArrowLeft", "j", "ArrowRight", "K", "Home", "End", "x"].map(actionForKey)).toEqual([
      "toggle", "back", "back", "forward", "forward", "first", "last", undefined,
    ]);
  });
});
