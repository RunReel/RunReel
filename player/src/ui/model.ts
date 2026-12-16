/** The player's logic that doesn't touch the page, kept apart so it can be tested without a browser. */

import { namesOf, type Names, type NameTables, type State, type Step, type Value } from "../core/trace";
import { formatValue } from "../view/format";

/** A reel's trace, in format 1 or format 2 (SPEC.md §5b). */
export type TraceFile = TraceV1 | TraceV2;

/** The trace formats this player reads. */
export const FORMATS = [1, 2] as const;

export interface TraceV1 {
  schema: 1;
  language: string;
  source: Source;
  steps: Step[];
  result?: Value;
  error?: string;
  stdout?: [number, string][];
  truncated?: true;
  stopped?: "timeout" | "interrupt";
}

/** Format 2's whole trace. Its tables name the functions and classes its steps refer to. */
export interface TraceV2 extends NameTables {
  schema: 2;
  language: string;
  python: string;
  run: { how: "script" | "call" | "module" | "test"; entry: string; file: number; focus: string[] };
  files: SourceFile[];
  calls: Record<string, unknown>;
  exceptions: { cls: number[]; text: string[]; c: number[]; ln: number[]; fate: number[]; by: number[]; ctx: number[]; fl: number[] };
  steps: Step[];
  result?: Value;
  error?: { text: string; x?: number };
  stdout?: [number, string, number][]; // [last step before the write or -1, text, running call or -1]
  truncated?: "steps" | "lines" | "calls" | "size";
  stopped?: "timeout" | "interrupt";
}

/** A file of format 2's project code: whole, or just the spans of the functions that ran. */
export interface SourceFile {
  path: string;
  text?: string;
  parts?: [number, string][];
}

export interface Source {
  file: string;
  text: string;
  entry: string;
}

/** The file, text and entry a reel shows: format 2's come from its entry file and run. */
export function sourceOf(trace: TraceFile): Source {
  if (trace.schema === 1) return trace.source;
  const file = trace.files[trace.run.file];
  return { file: file?.path ?? "", text: file ? textOf(file) : "", entry: trace.run.entry };
}

/** A file's text, with blank lines where only the spans of the functions that ran were kept. */
function textOf(file: SourceFile): string {
  if (file.text !== undefined) return file.text;
  const lines: string[] = [];
  for (const [first, text] of file.parts ?? []) {
    text.split("\n").forEach((line, i) => {
      lines[first - 1 + i] = line;
    });
  }
  return Array.from(lines, (line) => line ?? "").join("\n");
}

/** What a format 2 trace's tables name; format 1 steps carry their names themselves. */
export function namesFor(trace: TraceFile): Names | undefined {
  return trace.schema === 2 ? namesOf(trace) : undefined;
}

/** What an exception step says: format 1 gives the text, format 2 the exception's row. */
export function exceptionText(trace: TraceFile, state: State): string {
  if (state.exc !== undefined) return state.exc;
  const x = state.x;
  if (trace.schema !== 2 || x === undefined || x < 0) return "exception";
  const { cls, text, fl } = trace.exceptions;
  const name = namesOf(trace).classes[cls[x] ?? -1] ?? "exception";
  const message = text[x] ?? "";
  if (((fl[x] ?? 0) & 8) !== 0) return message; // built from its arguments, as Type(args)
  return message ? `${name}: ${message}` : name;
}

/** How the run ended in error, or "" if it didn't. */
export function errorText(trace: TraceFile): string {
  const error = trace.error;
  return error === undefined ? "" : typeof error === "string" ? error : error.text;
}

/** The badge for a run that was stopped, and how it was stopped. */
export const STOPS = {
  timeout: { badge: "timed out", how: "at the time limit" },
  interrupt: { badge: "interrupted", how: "with Ctrl+C" },
} as const;

/** The limits that cut a run short, by format 2's truncated. At "lines", a run recording calls
 * without their lines stopped recording lines and carried on recording calls. */
const LIMITS = {
  steps: "the step limit",
  lines: "the step limit",
  calls: "the call limit",
  size: "the size cap",
} as const;

/** The limit a run went past, or "" if it wasn't cut short. Format 1 has only the step limit. */
export function limitOf(trace: TraceFile): string {
  if (!trace.truncated) return "";
  return trace.truncated === true ? LIMITS.steps : LIMITS[trace.truncated];
}

/** What the last step says about a run that ended early, or "" if it didn't. */
export function endNote(trace: TraceFile): string {
  const how = trace.stopped ? STOPS[trace.stopped].how : "";
  const limit = limitOf(trace);
  if (limit) {
    const kept = trace.truncated === "lines" ? "after it only its calls were recorded" : "only the first steps were recorded";
    return how ? `The run went on past ${limit}, so ${kept}, and it was stopped ${how}.` : `The run went on past ${limit}; ${kept}.`;
  }
  return how ? `The run was stopped here, ${how}.` : "";
}

/** A line shown above a step's variables, red if it tells of an exception. */
export interface StepNote {
  text: string;
  error: boolean;
}

/** What a step did that its variables don't show: its return, yield or unwind, or the exception
 * it raised; and at the last step, how the run ended. */
export function stepNotes(trace: TraceFile, state: State, last: boolean): StepNote[] {
  const notes: StepNote[] = [];
  if (state.ev === "return" && state.how === "unwind") {
    notes.push({ text: `↩ leaves because of ${exceptionText(trace, state)}`, error: true });
  } else if (state.ev === "return") {
    const verb = state.how === "yield" ? "yields" : "returns";
    notes.push({ text: `↩ ${verb} ${formatValue(state.ret, state.heap, 1)}`, error: false });
  }
  if (state.ev === "exception") notes.push({ text: `⚠ ${exceptionText(trace, state)}`, error: true });
  const error = errorText(trace);
  if (last && error) notes.push({ text: `The run ended with ${error}`, error: true });
  const note = endNote(trace);
  if (last && note) notes.push({ text: note, error: false });
  return notes;
}

/** Playback speeds. 1× plays two steps a second. */
export const SPEEDS = [0.1, 0.2, 0.5, 1, 2, 4, 8];
const STEPS_PER_SECOND = 2;
/** How long a moving element takes to reach its new place, at 1× and when stepping by hand. */
export const MOVE_MS = 260;

/** The time between steps when playing at speed. */
export function stepMs(speed: number): number {
  return 1000 / (STEPS_PER_SECOND * speed);
}

/** How long moves take when playing at speed: stretched below 1×, so 0.1× is slow motion,
 * and never shorter than at 1×. Either way a move ends well before the next step starts. */
export function moveMs(speed: number): number {
  return Math.round(MOVE_MS / Math.min(speed, 1));
}

/** For each source line, the first step that runs it, so lines can be shaded once they've run. */
export function firstSteps(steps: readonly Step[]): Map<number, number> {
  const first = new Map<number, number>();
  steps.forEach((step, n) => {
    if (!first.has(step.line)) first.set(step.line, n);
  });
  return first;
}

/** Everything printed up to and including step n. */
export function printedBy(stdout: readonly (readonly [number, string, ...number[]])[] | undefined, n: number): string {
  return (stdout ?? []).filter(([step]) => step <= n).map(([, text]) => text).join("");
}

/**
 * The index of the step a link like #step=12 opens. Links count steps from 1, as the counter
 * does, so #step=12 is the step the counter calls 12, at index 11. Clamped to the trace; the
 * first step when there's no link.
 */
export function stepFromHash(hash: string, count: number): number {
  const match = /(?:^#|&)step=(\d+)/.exec(hash);
  const n = match ? Number(match[1]) - 1 : 0;
  return Math.min(Math.max(n, 0), Math.max(count - 1, 0));
}

/** The link to the step at index n: #step= and the number the counter shows for it. */
export function hashForStep(n: number): string {
  return `#step=${n + 1}`;
}

export type Action = "toggle" | "back" | "forward" | "first" | "last";

/** Keyboard shortcuts: Space plays or pauses, ← and J step back, → and K step forward. */
export function actionForKey(key: string): Action | undefined {
  switch (key) {
    case " ":
      return "toggle";
    case "ArrowLeft":
    case "j":
    case "J":
      return "back";
    case "ArrowRight":
    case "k":
    case "K":
      return "forward";
    case "Home":
      return "first";
    case "End":
      return "last";
    default:
      return undefined;
  }
}
