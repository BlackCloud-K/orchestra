import { describe, expect, it } from "vitest";
import type { DelegationView } from "../src/types/console";
import {
  layoutDelegationGraph,
  segmentPath,
  type GraphSegment,
} from "../src/utils/delegationGraph";

function at(minute: number): string {
  return new Date(Date.UTC(2026, 11, 15, 8, minute, 0)).toISOString();
}

function ask(id: string, extra: Partial<DelegationView> = {}): DelegationView {
  return {
    ask_id: id,
    parent: { member: "C-1.m1", turn: "T-1" },
    target: "codex",
    status: "running",
    model: "gpt-6",
    ...extra,
  };
}

function done(id: string, accepted: number, finished: number, extra: Partial<DelegationView> = {}) {
  return ask(id, {
    status: "done_unclaimed",
    accepted_seq: accepted * 10,
    accepted_at: at(accepted),
    finished_at: at(finished),
    ...extra,
  });
}

function delivered(id: string, accepted: number, finished: number, delivery: number, seq: number) {
  return done(id, accepted, finished, {
    status: "handed_back",
    delivered_at: at(delivery),
    delivered_seq: seq,
  });
}

const kinds = (l: ReturnType<typeof layoutDelegationGraph>) =>
  l.rows.map((r) => `${r.kind}:${r.asks.join("+")}`);
const laneOf = (l: ReturnType<typeof layoutDelegationGraph>, id: string) =>
  l.lanes.find((x) => x.ask === id)?.lane;
const segs = <T extends GraphSegment["type"]>(
  l: ReturnType<typeof layoutDelegationGraph>,
  type: T,
) => l.segments.filter((s): s is Extract<GraphSegment, { type: T }> => s.type === type);

describe("delegation graph layout", () => {
  it("is empty without delegations", () => {
    const l = layoutDelegationGraph([]);
    expect(l.rows).toEqual([]);
    expect(l.segments).toEqual([]);
    expect(l.laneCount).toBe(0);
  });

  it("starts delegations of one ask.accepted together, on one row and one shared line", () => {
    const l = layoutDelegationGraph([
      ask("Q-1", { accepted_seq: 7, accepted_at: at(0) }),
      ask("Q-2", { accepted_seq: 7, accepted_at: at(0), target: "agy" }),
    ]);
    expect(kinds(l)).toEqual(["fork:Q-1+Q-2"]);
    expect(l.rows[0]?.lines).toBe(2);
    expect(l.rows[0]?.height).toBe(2 * l.rowHeight);
    expect(l.nodes.filter((n) => n.kind === "turn")).toHaveLength(1);
    const forks = segs(l, "fork");
    expect(forks.map((f) => f.y)).toEqual([l.rows[0]?.mid, l.rows[0]?.mid]);
    expect(forks.every((f) => f.x0 === l.segments.find((s) => s.type === "main")?.x)).toBe(true);
    expect(new Set(l.lanes.map((x) => x.lane)).size).toBe(2);
  });

  it("never groups by time: the same instant with different events stays apart", () => {
    const l = layoutDelegationGraph([
      ask("Q-1", { accepted_seq: 7, accepted_at: at(0) }),
      ask("Q-2", { accepted_seq: 8, accepted_at: at(0) }),
    ]);
    expect(kinds(l)).toEqual(["fork:Q-1", "fork:Q-2"]);
  });

  it("gives every finish its own row, and every separate delivery its own merge row", () => {
    const l = layoutDelegationGraph([
      delivered("Q-1", 0, 2, 5, 50),
      delivered("Q-2", 0, 3, 6, 60),
    ].map((d) => ({ ...d, accepted_seq: 5 })));
    expect(kinds(l)).toEqual([
      "fork:Q-1+Q-2",
      "finish:Q-1",
      "finish:Q-2",
      "merge:Q-1",
      "merge:Q-2",
    ]);
    // Earlier to end goes innermost.
    expect(laneOf(l, "Q-1")).toBeLessThan(laneOf(l, "Q-2") ?? 0);
    const merges = segs(l, "merge");
    expect(merges).toHaveLength(2);
    expect(l.nodes.filter((n) => n.kind === "merge")).toHaveLength(2);
  });

  it("merges what one ask.delivered handed over on one row", () => {
    const l = layoutDelegationGraph([
      delivered("Q-1", 0, 2, 5, 50),
      delivered("Q-2", 1, 3, 5, 50),
    ]);
    expect(kinds(l)).toEqual([
      "fork:Q-1",
      "fork:Q-2",
      "finish:Q-1",
      "finish:Q-2",
      "merge:Q-1+Q-2",
    ]);
    const merge = l.rows.at(-1);
    expect(merge?.lines).toBe(2);
    expect(segs(l, "merge").map((m) => m.y)).toEqual([merge?.mid, merge?.mid]);
    expect(l.nodes.filter((n) => n.kind === "merge")).toHaveLength(1);
  });

  it("treats a delivery without a delivered_seq as one delivery each", () => {
    const old = (id: string, a: number, f: number) =>
      done(id, a, f, { status: "handed_back", delivered_at: at(9) });
    const l = layoutDelegationGraph([old("Q-1", 0, 1), old("Q-2", 0, 2)]);
    expect(kinds(l).filter((k) => k.startsWith("merge"))).toEqual(["merge:Q-1", "merge:Q-2"]);
  });

  it("draws the part after the finish faint and a running lane solid to the end", () => {
    const l = layoutDelegationGraph([
      done("Q-1", 0, 1),
      ask("Q-2", { accepted_seq: 99, accepted_at: at(2) }),
    ]);
    const lane1 = segs(l, "lane").filter((s) => s.ask === "Q-1");
    expect(lane1.map((s) => s.style)).toEqual(["solid", "faint"]);
    expect(lane1[1]?.y2).toBe(l.height);
    const lane2 = segs(l, "lane").filter((s) => s.ask === "Q-2");
    expect(lane2.map((s) => s.style)).toEqual(["solid"]);
    expect(lane2[0]?.y2).toBe(l.height);
    expect(segs(l, "merge").filter((m) => m.ask === "Q-2")).toEqual([]);
    expect(kinds(l)).toEqual(["fork:Q-1", "finish:Q-1", "fork:Q-2"]);
  });

  it("marks failed and refused finishes red and nothing else", () => {
    const l = layoutDelegationGraph([
      done("Q-1", 0, 1, { status: "failed" }),
      done("Q-2", 2, 3, { denied_count: 2, denied: ["rm x"] }),
      done("Q-3", 4, 5),
      done("Q-4", 6, 7, { status: "cancelled" }),
    ]);
    const red = l.nodes.filter((n) => n.kind === "finish").map((n) => [n.asks[0], n.red]);
    expect(red).toEqual([
      ["Q-1", true],
      ["Q-2", true],
      ["Q-3", false],
      ["Q-4", false],
    ]);
  });

  it("reuses a lane after its merge", () => {
    const l = layoutDelegationGraph([
      delivered("Q-1", 0, 1, 2, 20),
      done("Q-2", 3, 4, { accepted_seq: 31 }),
    ]);
    expect(laneOf(l, "Q-1")).toBe(1);
    expect(laneOf(l, "Q-2")).toBe(1);
    expect(l.laneCount).toBe(1);
  });

  it("puts a later start inside and keeps the outer lane's vertical free of hops when it can", () => {
    // Q-1 stays (never delivered); Q-2 starts later, merges first: inner.
    const l = layoutDelegationGraph([
      ask("Q-1", { accepted_seq: 1, accepted_at: at(0) }),
      delivered("Q-2", 1, 2, 3, 30),
    ]);
    expect(l.laneCount).toBe(2);
    expect(laneOf(l, "Q-2")).toBeLessThan(laneOf(l, "Q-1") ?? 0);
    expect(segs(l, "lane").every((s) => s.hops.length === 0)).toBe(true);
  });

  it("draws a hop on the vertical line where a crossing cannot be avoided", () => {
    // Q-1 starts first and is delivered first, but Q-2 starts while it lives: either Q-2's fork
    // line or Q-1's merge line must cross the other lane. Q-2 sits inside (later start).
    const l = layoutDelegationGraph([
      { ...delivered("Q-1", 0, 1, 5, 50), accepted_seq: 1 },
      { ...delivered("Q-2", 2, 3, 8, 80), accepted_seq: 2 },
    ]);
    expect(laneOf(l, "Q-1")).toBe(2);
    expect(laneOf(l, "Q-2")).toBe(1);
    const mergeOfQ1 = l.rows.find((r) => r.kind === "merge" && r.asks[0] === "Q-1");
    const hopped = segs(l, "lane").filter((s) => s.hops.length > 0);
    expect(hopped.map((s) => s.ask)).toEqual(["Q-2"]);
    expect(hopped[0]?.hops).toEqual([mergeOfQ1?.mid]);
    expect(segmentPath(hopped[0] as GraphSegment, l)).toContain("A 3 3 0 0 1");
    // Every crossing of a horizontal line over a live lane is a hop, and nothing else is.
    const lines = [...segs(l, "fork"), ...segs(l, "merge")];
    for (const h of lines) {
      for (const lane of segs(l, "lane")) {
        const crosses =
          lane.x > Math.min(h.x0, h.x1) &&
          lane.x < Math.max(h.x0, h.x1) &&
          h.y > lane.y1 &&
          h.y < lane.y2;
        expect(lane.hops.includes(h.y)).toBe(crosses);
      }
    }
  });

  it("keeps lines apart without a hop when the lanes can be ordered", () => {
    const l = layoutDelegationGraph([
      ask("Q-1", { accepted_seq: 1, accepted_at: at(0) }),
      delivered("Q-2", 1, 2, 3, 30),
      delivered("Q-3", 4, 5, 6, 60),
    ]);
    expect(l.laneCount).toBe(2);
    expect(segs(l, "lane").flatMap((s) => s.hops)).toEqual([]);
  });

  it("draws a continuation dashed, on the lane of what it continues once that is free", () => {
    const l = layoutDelegationGraph([
      delivered("Q-1", 0, 1, 2, 20),
      done("Q-2", 3, 4, { accepted_seq: 40, continue_from: "Q-1" }),
    ]);
    expect(laneOf(l, "Q-2")).toBe(laneOf(l, "Q-1"));
    const fork = segs(l, "fork").find((f) => f.ask === "Q-2");
    expect(fork?.style).toBe("dashed");
    expect(fork?.from).toBe("main");
    const lane = segs(l, "lane").filter((s) => s.ask === "Q-2");
    expect(lane.map((s) => s.style)).toEqual(["dashed", "faint"]);
  });

  it("starts a continuation from the lane it continues while that is still live", () => {
    const l = layoutDelegationGraph([
      done("Q-1", 0, 1),
      done("Q-2", 3, 4, { accepted_seq: 40, continue_from: "Q-1" }),
    ]);
    const fork = segs(l, "fork").find((f) => f.ask === "Q-2");
    expect(fork?.from).toBe("Q-1");
    expect(fork?.x0).toBe(l.lanes.find((x) => x.ask === "Q-1")?.x);
    expect(l.lanes.find((x) => x.ask === "Q-2")?.continuedFrom).toBe("Q-1");
    expect(laneOf(l, "Q-2")).not.toBe(laneOf(l, "Q-1"));
  });

  it("shows records without the new fields, one after the other", () => {
    const l = layoutDelegationGraph([
      ask("Q-2", { status: "handed_back" }),
      ask("Q-1", { status: "done_unclaimed" }),
      ask("Q-3"),
    ]);
    expect(kinds(l)).toEqual([
      "fork:Q-1",
      "finish:Q-1",
      "fork:Q-2",
      "finish:Q-2",
      "merge:Q-2",
      "fork:Q-3",
    ]);
    expect(l.rows.every((r) => Number.isFinite(r.mid))).toBe(true);
    expect(l.width).toBeGreaterThan(0);
  });

  it("writes rounded corners and only horizontal and vertical runs", () => {
    const l = layoutDelegationGraph([delivered("Q-1", 0, 1, 2, 20)]);
    const fork = segs(l, "fork")[0];
    const merge = segs(l, "merge")[0];
    expect(fork && segmentPath(fork, l)).toMatch(/^M [\d.]+ [\d.]+ H [\d.]+ Q [\d.]+ [\d.]+ [\d.]+ [\d.]+$/);
    expect(merge && segmentPath(merge, l)).toMatch(/^M [\d.]+ [\d.]+ Q [\d.]+ [\d.]+ [\d.]+ [\d.]+ H [\d.]+$/);
    const lane = segs(l, "lane")[0];
    expect(lane?.y1).toBe((l.rows[0]?.mid ?? 0) + l.radius);
  });
});
