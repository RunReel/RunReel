/**
 * Trace formats 1 and 2 on the player side: the types plus a decoder that rebuilds any step.
 * A keyframe is a delta from the empty state, so one function, applyStep, decodes both, in
 * either format. Format 2 (SPEC.md §5b) sends a frame's function and an object's class as
 * indexes in its trace's tables, which Names turns back into format 1's fn and cls. The formal
 * definitions are schema/trace-v1.schema.json and schema/trace-v2.schema.json.
 */

export type Value =
  | null
  | boolean
  | number
  | string
  | { ref: number }
  | { inf: 1 | -1 }
  | { nan: 1 }
  | { bigint: string }
  | { float: string } // a float as Python prints it, where JSON would print it differently: 1.0, -0.0
  | { masked: number }; // format 2: the n-th distinct secret in the run, left out

export type Event = "call" | "line" | "return" | "exception";

/** Format 2: a call that resumes a generator or coroutine, or a return that isn't a plain one. */
export type How = "resume" | "yield" | "unwind";

/**
 * An object that variables refer to. Which fields are present depends on t. cls is its class's
 * name; a format 2 trace gives c, its class's index in classes, which decoding turns into cls.
 */
export interface HeapObject {
  t: "seq" | "map" | "obj" | "repr";
  cls: string;
  c?: number;
  items?: unknown[]; // seq: values; map: [key, value] pairs
  more?: number; // items left out beyond the size cap
  fields?: Record<string, Value>; // obj only
  v?: string; // repr only
}

/** An object as a step sends it whole: format 2 leaves out cls. */
export type SentObject = Omit<HeapObject, "cls"> & { cls?: string };

/** One edit to items: replace the item at index, or remove count items at start and insert items. */
export type Op = [index: number, item: unknown] | [start: number, count: number, items: unknown[]];

/**
 * Changes to an object that keeps its t and cls. ops edit a seq's or map's items, using the
 * indices from before the patch; set and del edit an obj's fields; more replaces the count of
 * items left out (0 removes it).
 */
export interface ObjectPatch {
  ops?: Op[];
  set?: Record<string, Value>;
  del?: string[];
  more?: number;
}

/** Changes to a frame. fn is format 1's function name, f format 2's index in fns. */
export interface FramePatch {
  fn?: string;
  f?: number;
  line?: number;
  set?: Record<string, Value>;
  del?: string[];
}

/**
 * What one step changed. Format 2 sends stack changes as st, [keep, ...push], on deltas, an
 * exception as x, its index in exceptions, instead of exc, and adds how.
 */
export interface Step {
  ev: Event;
  line: number;
  key?: true;
  stack?: number[];
  st?: number[];
  frames?: Record<string, FramePatch>;
  heap?: Record<string, SentObject | ObjectPatch>;
  gc?: number[];
  ret?: Value;
  exc?: string;
  how?: How;
  x?: number;
}

export interface Frame {
  fid: number;
  fn: string;
  f?: number;
  line: number;
  locals: Record<string, Value>;
}

/** The full program state after one step. */
export interface State {
  ev: Event;
  line: number;
  stack: Frame[];
  heap: Record<string, HeapObject>;
  ret?: Value;
  exc?: string;
  how?: How;
  x?: number;
}

/** What a format 2 trace's tables say about its steps: the name of each function and class. */
export interface Names {
  fns: string[];
  classes: string[];
  objs: number[];
}

/** The tables Names reads, as a format 2 trace has them. */
export interface NameTables {
  fns: [number, string, ...unknown[]][];
  classes: string[][];
  objs: number[];
}

/** The names in a format 2 trace's tables, as format 1 gives them: a function's own name, the
 * last part of its qualified name, and a class's __name__. */
export function namesOf(tables: NameTables): Names {
  const last = (qualname: string): string => qualname.slice(qualname.lastIndexOf(".") + 1);
  return {
    fns: tables.fns.map((fn) => last(fn[1])),
    classes: tables.classes.map((cls) => cls[2] ?? last(cls[1] ?? "")),
    objs: tables.objs,
  };
}

export function emptyState(): State {
  return { ev: "line", line: 0, stack: [], heap: {} };
}

/** Rebuild the state after step n by replaying from the nearest keyframe at or before it.
 * A format 2 trace's steps need its names to fill in fn and cls; without them those stay empty. */
export function stateAt(steps: readonly Step[], n: number, names?: Names): State {
  if (!Number.isInteger(n) || n < 0 || n >= steps.length) {
    throw new RangeError(`step ${n} is out of range for ${steps.length} steps`);
  }
  let k = n;
  while (!steps[k]?.key) {
    if (k === 0) throw new Error("the first step must be a keyframe");
    k -= 1;
  }
  const state = emptyState();
  for (const step of steps.slice(k, n + 1)) applyStep(state, step, names);
  return state;
}

/** Apply one step of either format to state in place. Used by stateAt and for playing forward. */
export function applyStep(state: State, step: Step, names?: Names): void {
  if (step.key) {
    state.stack = [];
    state.heap = {};
  }
  state.ev = step.ev;
  state.line = step.line;
  delete state.ret;
  delete state.exc;
  delete state.how;
  delete state.x;
  let fids = step.stack;
  if (!fids && step.st) {
    const [keep = 0, ...push] = step.st;
    fids = [...state.stack.slice(0, keep).map((frame) => frame.fid), ...push];
  }
  if (fids) {
    const byFid = new Map(state.stack.map((frame) => [frame.fid, frame]));
    state.stack = fids.map((fid) => byFid.get(fid) ?? { fid, fn: "", line: 0, locals: {} });
  }
  const top = state.stack[state.stack.length - 1];
  if (top) top.line = step.line;
  const byFid = new Map(state.stack.map((frame) => [frame.fid, frame]));
  for (const [fid, patch] of Object.entries(step.frames ?? {})) {
    const frame = byFid.get(Number(fid));
    if (!frame) throw new Error(`frame ${fid} is not on the stack`);
    if (patch.fn !== undefined) frame.fn = patch.fn;
    if (patch.f !== undefined) {
      frame.f = patch.f;
      frame.fn = names?.fns[patch.f] ?? "";
    }
    if (patch.line !== undefined) frame.line = patch.line;
    // Spread, not Object.assign, so a variable named __proto__ stays an ordinary variable.
    if (patch.set) frame.locals = { ...frame.locals, ...patch.set };
    for (const name of patch.del ?? []) delete frame.locals[name];
  }
  for (const [id, entry] of Object.entries(step.heap ?? {})) {
    if ("t" in entry) state.heap[id] = named(copyObject(entry), Number(id), names);
    else applyPatch(state.heap[id], entry);
  }
  for (const id of step.gc ?? []) delete state.heap[String(id)];
  if (step.ret !== undefined) state.ret = step.ret;
  if (step.exc !== undefined) state.exc = step.exc;
  if (step.how !== undefined) state.how = step.how;
  if (step.x !== undefined) state.x = step.x;
}

/** A format 2 object with its class filled in, from c or else objs; a format 1 object as it is. */
function named(obj: SentObject, id: number, names?: Names): HeapObject {
  if (obj.cls !== undefined) return obj as HeapObject;
  const c = obj.c ?? (id > 0 ? names?.objs[id - 1] : undefined);
  const out: HeapObject = { ...obj, cls: c !== undefined ? (names?.classes[c] ?? "") : "" };
  if (c !== undefined) out.c = c;
  return out;
}

/** Edit an object in place. Ops index the items as they were, so they run back to front. */
function applyPatch(obj: HeapObject | undefined, patch: ObjectPatch): void {
  if (!obj) throw new Error("a patch needs an existing object");
  if (patch.ops) {
    const items = obj.items;
    if (!items) throw new Error("ops need a seq or map");
    for (const op of patch.ops.slice().reverse()) {
      if (op.length === 2) items[op[0]] = op[1];
      else items.splice(op[0], op[1], ...op[2]);
    }
  }
  if (patch.set || patch.del) {
    if (!obj.fields) throw new Error("set and del need an obj");
    // Spread, not Object.assign, so a field named __proto__ stays an ordinary field.
    const fields = { ...obj.fields, ...patch.set };
    for (const name of patch.del ?? []) delete fields[name];
    obj.fields = fields;
  }
  if (patch.more !== undefined) {
    if (patch.more > 0) obj.more = patch.more;
    else delete obj.more;
  }
}

/** A copy whose items or fields can be patched without changing the trace itself. */
function copyObject<T extends SentObject>(obj: T): T {
  const copy: T = { ...obj };
  if (obj.items) copy.items = obj.items.slice();
  if (obj.fields) copy.fields = { ...obj.fields };
  return copy;
}
