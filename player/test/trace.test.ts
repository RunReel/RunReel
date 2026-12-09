import { describe, expect, it } from "vitest";

import { applyStep, emptyState, namesOf, stateAt, type HeapObject, type NameTables, type State, type Step } from "../src/core/trace";
import sampleStates from "../../tests/fixtures/sample-states.json";
import sampleTrace from "../../tests/fixtures/sample-trace.json";
import frozenStates from "../../tests/fixtures/v1/sample-states.json";
import frozenTrace from "../../tests/fixtures/v1/sample-trace.json";
import v2Sample from "../../tests/fixtures/v2/sample-states.json";
import v2Trace from "../../tests/fixtures/v2/sample-trace.json";

// The same reference files the Python tests use, so both decoders must agree exactly.
const steps = sampleTrace.steps as unknown as Step[];
const expected = sampleStates as unknown as State[];

describe("trace decoder", () => {
  it("rebuilds every state of the reference trace from its nearest keyframe", () => {
    expected.forEach((state, n) => expect(stateAt(steps, n)).toEqual(state));
  });

  it("plays forward one step at a time to the same states", () => {
    const state = emptyState();
    steps.forEach((step, n) => {
      applyStep(state, step);
      expect(state).toEqual(expected[n]);
    });
  });

  it("applies patches without changing the trace itself", () => {
    const list = (): HeapObject => ({ t: "seq", cls: "list", items: [1, 2, 3], more: 5 });
    const node = (): HeapObject => ({ t: "obj", cls: "Node", fields: { val: 1, next: null } });
    const trace: Step[] = [
      { ev: "line", line: 1, key: true, heap: { "1": list(), "2": node() } },
      {
        ev: "line",
        line: 2,
        heap: {
          // Back to front: append 7 and 8, remove the 2, then replace the 1 with 9.
          "1": { ops: [[0, 9], [1, 1, []], [3, 0, [7, 8]]], more: 0 },
          "2": { set: { next: { ref: 1 } }, del: ["val"] },
        },
      },
    ];
    expect(stateAt(trace, 1).heap).toEqual({
      "1": { t: "seq", cls: "list", items: [9, 3, 7, 8] },
      "2": { t: "obj", cls: "Node", fields: { next: { ref: 1 } } },
    });
    expect(stateAt(trace, 0).heap).toEqual({ "1": list(), "2": node() });
  });

  it("keeps a field named __proto__ as an ordinary field", () => {
    const trace = JSON.parse(
      '[{"ev":"line","line":1,"key":true,"heap":{"1":{"t":"obj","cls":"C","fields":{}}}},' +
        '{"ev":"line","line":2,"heap":{"1":{"set":{"__proto__":{"ref":1}}}}}]',
    ) as Step[];
    const fields = stateAt(trace, 1).heap["1"]?.fields;
    expect(Object.keys(fields ?? {})).toEqual(["__proto__"]);
    expect(Object.getPrototypeOf(fields)).toBe(Object.prototype);
  });

  it("keeps a variable named __proto__ as an ordinary variable", () => {
    const trace = JSON.parse(
      '[{"ev":"line","line":1,"key":true,"stack":[1],"frames":{"1":{"fn":"f","set":{"x":1}}},"heap":{"1":{"t":"obj","cls":"C","fields":{}}}},' +
        '{"ev":"line","line":2,"frames":{"1":{"set":{"__proto__":{"ref":1}}}}}]',
    ) as Step[];
    const locals = stateAt(trace, 1).stack[0]!.locals;
    expect(Object.entries(locals)).toEqual([["x", 1], ["__proto__", { ref: 1 }]]);
    expect(Object.getPrototypeOf(locals)).toBe(Object.prototype);
  });

  it("rejects a trace that doesn't start with a keyframe", () => {
    expect(() => stateAt([{ ev: "line", line: 1 }], 0)).toThrow("keyframe");
  });
});

describe("format 2", () => {
  // The hand-written sample the Python tests use: its trace, and the states it must decode to.
  const steps = v2Trace.steps as unknown as Step[];
  const names = namesOf(v2Trace as unknown as NameTables);
  const expected = v2Sample.states as unknown as State[];

  it("rebuilds every state of the sample, with names from its tables", () => {
    expected.forEach((state, n) => expect(stateAt(steps, n, names)).toEqual(state));
  });

  it("plays the sample forward one step at a time to the same states", () => {
    const state = emptyState();
    steps.forEach((step, n) => {
      applyStep(state, step, names);
      expect(state).toEqual(expected[n]);
    });
  });

  it("decodes without the tables, all but the names", () => {
    const state = stateAt(steps, 12);
    expect(state.stack.map((frame) => [frame.fid, frame.fn, frame.f])).toEqual([[1, "", 0], [4, "", 3]]);
    expect(state.heap["4"]).toEqual({ t: "repr", cls: "", v: "<generator object ticks>" });
    expect([state.ev, state.x, state.how]).toEqual(["exception", 0, undefined]);
  });

  it("reads yields, resumes, unwinds and exceptions", () => {
    const at = (n: number): State => stateAt(steps, n, names);
    expect([at(10).how, at(10).ret]).toEqual(["yield", 0]);
    expect([at(11).how, at(19).how]).toEqual(["resume", "resume"]);
    expect([at(21).how, at(21).ret]).toEqual([undefined, null]);
    expect([at(26).how, at(26).x, "ret" in at(26)]).toEqual(["unwind", 1, false]);
  });

  it("names functions and classes as format 1 does", () => {
    const tables: NameTables = {
      fns: [[0, "outer.<locals>.inner", 3, [], 0], [0, "Cart.total", 9, ["self"], 0]],
      classes: [["app", "Order.Line"], ["app", "Order.Item", "Renamed"]],
      objs: [1, 0],
    };
    expect(namesOf(tables)).toEqual({ fns: ["inner", "total"], classes: ["Line", "Renamed"], objs: [1, 0] });
  });

  it("still decodes the format 1 sample frozen for it", () => {
    const frozen = frozenStates as unknown as State[];
    (frozenTrace.steps as unknown as Step[]).forEach((_, n, all) => expect(stateAt(all, n)).toEqual(frozen[n]));
  });
});

