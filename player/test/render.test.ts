import { describe, expect, it } from "vitest";

import { stateAt } from "../src/core/trace";
import { composeScene } from "../src/render/compose";
import { sceneToSvg, type Item } from "../src/render/scene";
import { namesFor, sourceOf, type TraceFile } from "../src/ui/model";
import { inferViews, type GridView } from "../src/view/infer";
import type { State } from "../src/core/trace";
import binarySearch from "../../tests/fixtures/golden/py312/binary_search.json";
import bstInsert from "../../tests/fixtures/golden/py312/bst_insert.json";
import dijkstra from "../../tests/fixtures/golden/py312/dijkstra.json";
import lcs from "../../tests/fixtures/golden/py312/lcs.json";
import reverseList from "../../tests/fixtures/golden/py312/reverse_list.json";

const TRACES = { binary_search: binarySearch, bst_insert: bstInsert, dijkstra, lcs, reverse_list: reverseList } as const;
/** A golden's state after step n, named from its tables. */
const stateOf = (golden: unknown, n: number) => stateAt((golden as TraceFile).steps, n, namesFor(golden as TraceFile));
const linesOf = (golden: unknown) => sourceOf(golden as TraceFile).text.split("\n");
const sceneAt = (golden: unknown, n: number) =>
  composeScene(inferViews(stateOf(golden, n), n > 0 ? stateOf(golden, n - 1) : undefined, linesOf(golden)));

describe("renderers", () => {
  // Golden SVGs at a few steps of each example; update with `npx vitest run -u`.
  for (const [name, n] of [["binary_search", 9], ["binary_search", 16], ["bst_insert", 83], ["dijkstra", 28], ["dijkstra", 59], ["lcs", 34], ["lcs", 39], ["reverse_list", 37], ["reverse_list", 61]] as const) {
    it(`draws ${name} at step ${n}`, async () => {
      await expect(sceneToSvg(sceneAt(TRACES[name], n))).toMatchFileSnapshot(`golden/${name}-${n}.svg`);
    });
  }

  it("keeps an object's element key and place as the tree grows", () => {
    const keyed = (n: number) => new Map(sceneAt(bstInsert, n).items.filter((i) => i.type === "circle").map((i) => [i.key, i] as const));
    const early = keyed(29); // 5 with 3 on its left
    const late = keyed(87); // the full tree
    for (const [key, item] of early) {
      expect(late.has(key)).toBe(true);
      expect((late.get(key) as Item & { y: number }).y).toBe((item as Item & { y: number }).y);
    }
    expect(late.size).toBe(5);
  });

  it("outlines the grid cell being filled and shades the cells it reads", () => {
    const [grid] = inferViews(stateOf(lcs, 39), stateOf(lcs, 38), linesOf(lcs)) as [GridView];
    const boxes = sceneAt(lcs, 39).items.filter((i) => i.type === "box");
    expect(boxes.filter((i) => i.cls === "rr-focus").map((i) => i.key)).toEqual([`${grid.key}:focus`]);
    expect(boxes.filter((i) => i.cls === "rr-read").map((i) => i.key).sort()).toEqual([`${grid.key}:1:3`, `${grid.key}:2:2`]);
  });

  it("moves a list node to its new row as its next pointer turns round, keeping its keys", () => {
    // Steps 60 and 61: cur.next = prev moves node 2 from the front of the rest to the front of the reversed part.
    const keyed = (n: number) => new Map(sceneAt(reverseList, n).items.map((i) => [i.key, i] as const));
    const [before, after] = [keyed(60), keyed(61)];
    const two = [...after.values()].find((i) => i.type === "box" && i.text === "2")!;
    const moved = before.get(two.key) as Item & { x: number; y: number };
    expect(moved).toBeDefined();
    expect([(two as Item & { y: number }).y < moved.y, after.get(`list:next:${two.key.slice(5)}`)!.cls]).toEqual([true, "rr-edge rr-active"]);
  });

  it("draws the arrow back into a loop over the top of its row", () => {
    const node = (value: number, next: number) => ({ t: "obj", cls: "Node", fields: { value, next: { ref: next } } });
    const heap = { "1": node(3, 2), "2": node(2, 3), "3": node(0, 1) };
    const state = { ev: "line", line: 1, stack: [{ fid: 1, fn: "f", line: 1, locals: { head: { ref: 1 } } }], heap } as State;
    const items = composeScene(inferViews(state)).items;
    const top = Math.min(...items.filter((i) => i.type === "box").map((i) => (i as Item & { y: number }).y));
    const over = items.find((i) => i.key === "list:next:3:over") as Item & { y1: number; y2: number };
    expect(items.filter((i) => i.key.startsWith("list:next:3")).map((i) => i.key)).toEqual(["list:next:3:up", "list:next:3:over", "list:next:3"]);
    expect([over.y1 < top, over.y1 === over.y2]).toEqual([true, true]);
  });

  it("fans edges between the same nodes out as arcs, and draws an edge to itself as a loop", () => {
    const heap = { "1": { t: "map", cls: "dict", items: [[0, { ref: 2 }], [1, { ref: 3 }]] }, "2": { t: "seq", cls: "list", items: [1, 1, 1, 0] }, "3": { t: "seq", cls: "list", items: [] } };
    const state = { ev: "line", line: 1, stack: [{ fid: 1, fn: "f", line: 1, locals: { g: { ref: 1 } } }], heap } as State;
    const lines = composeScene(inferViews(state)).items.filter((i): i is Extract<Item, { type: "line" }> => i.type === "line");
    const [first, middle, last] = ["", "#1", "#2"].map((n) => lines.find((l) => l.key === `edge:1:0->1:1${n}`)!);
    expect(middle!.via).toBeUndefined(); // the middle one of three stays straight
    const side = (l: typeof first) => Math.sign((l!.via!.x - (l!.x1 + l!.x2) / 2) || (l!.via!.y - (l!.y1 + l!.y2) / 2));
    expect([side(first), side(last)].sort()).toEqual([-1, 1]); // and the others bend to either side
    expect(lines.filter((l) => l.key.startsWith("edge:1:0->1:0")).map((l) => [l.key, !!l.arrow])).toEqual([
      ["edge:1:0->1:0:out", false],
      ["edge:1:0->1:0:across", false],
      ["edge:1:0->1:0", true],
    ]);
  });

  it("draws an undirected graph without arrowheads, and a directed two-way pair as two arrows", () => {
    const graphOf = (lists: number[][]) => {
      const heap: Record<string, unknown> = { "1": { t: "map", cls: "dict", items: lists.map((_, i) => [i, { ref: i + 2 }]) } };
      lists.forEach((l, i) => (heap[String(i + 2)] = { t: "seq", cls: "list", items: l }));
      const state = { ev: "line", line: 1, stack: [{ fid: 1, fn: "f", line: 1, locals: { g: { ref: 1 } } }], heap } as State;
      return composeScene(inferViews(state));
    };
    const edges = (lists: number[][]) => graphOf(lists).items.filter((i): i is Extract<Item, { type: "line" }> => i.type === "line");
    expect(edges([[1], [0]]).map((l) => [l.key, !!l.arrow])).toEqual([["edge:1:0->1:1", false]]); // undirected
    const twoWay = edges([[1, 2], [0], []]);
    expect(twoWay.map((l) => [l.key, !!l.arrow, !!l.via])).toEqual([
      ["edge:1:0->1:1", true, true],
      ["edge:1:0->1:2", true, false],
      ["edge:1:1->1:0", true, true],
    ]);
    // A busy graph gets a bigger circle than a sparse one with the same nodes.
    const all = [0, 1, 2, 3, 4, 5];
    expect(graphOf(all.map((i) => all.filter((j) => j !== i))).width).toBeGreaterThan(graphOf(all.map((i) => [(i + 1) % 6])).width);
  });

  it("highlights the edge being relaxed", () => {
    const active = sceneAt(dijkstra, 28).items.filter((i) => i.type === "line" && i.cls.includes("rr-active"));
    expect(active).toHaveLength(1);
    expect(active[0]!.type === "line" && active[0]!.text).toBe("2");
  });

  it("escapes text so values can't inject markup", () => {
    const svg = sceneToSvg({ width: 10, height: 10, items: [{ key: "k", type: "label", x: 0, y: 0, text: "<script>&", cls: "" }] });
    expect(svg).toContain("&lt;script&gt;&amp;");
    expect(svg).not.toContain("<script>");
  });
});
