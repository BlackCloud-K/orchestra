/**
 * Layout of the delegation graph (T-171): a git-graph style flow chart of the `DelegationView`s
 * of one conversation, in the manner of VS Code's Source Control Graph.
 *
 * Pure: no DOM, no clock, no text of any model answer. It reads only the recorded fields of the
 * delegations. "Together" is decided by the events, never by time:
 *  - started together: the same `ask.accepted` event (same `accepted_seq`), one fork row;
 *  - delivered together: the same `ask.delivered` event (same `delivered_seq`), one merge row;
 *  - a finish, a failure or a refusal is always its own row.
 * Timestamps only order the rows.
 *
 * Geometry: the main line (the conversation) is lane 0. A fork leaves the main line to the right
 * at the row's midline and turns down into the lane of each delegation; a merge leaves the lane
 * to the left back to the main line on the delivery row. Only horizontal and vertical lines, with
 * small rounded corners. Where a horizontal line must cross the vertical line of another lane,
 * that vertical line gets a small hop (the two are not connected).
 */

import type { DelegationStatus, DelegationView, Vendor } from "../types/console";

export interface GraphOptions {
  /** Height of one text line; a row holds one line per delegation it names. */
  rowHeight?: number;
  /** Distance between two lanes. */
  laneWidth?: number;
  /** Radius of the rounded corners (VS Code: 5). */
  radius?: number;
  /** Left padding: where the main line stands. */
  padX?: number;
  /** Half-width of a hop over a crossing line. */
  hop?: number;
}

export type RowKind = "fork" | "finish" | "merge";
export type LineStyle = "solid" | "faint" | "dashed";

export interface GraphRow {
  index: number;
  kind: RowKind;
  /** The delegations of the row (one per text line), oldest first. */
  asks: string[];
  member: string | null;
  turn: string | null;
  top: number;
  /** The y of the first line's midline: the node and the horizontal lines are here. */
  mid: number;
  height: number;
  lines: number;
}

export interface GraphLane {
  ask: string;
  vendor: Vendor;
  /** 1-based: the main line is lane 0. */
  lane: number;
  x: number;
  continued: boolean;
  /** The delegation whose session this one continues, when it is in the graph. */
  continuedFrom: string | null;
}

export type GraphSegment =
  | { type: "main"; x: number; y1: number; y2: number }
  | {
      type: "lane";
      ask: string;
      vendor: Vendor;
      x: number;
      y1: number;
      y2: number;
      style: LineStyle;
      /** y of each horizontal line this vertical line hops over. */
      hops: number[];
    }
  | {
      type: "fork";
      ask: string;
      vendor: Vendor;
      /** Where the horizontal line starts: the main line, or the lane of the continued one. */
      x0: number;
      x1: number;
      y: number;
      style: LineStyle;
      from: "main" | string;
    }
  | { type: "merge"; ask: string; vendor: Vendor; x0: number; x1: number; y: number };

export interface GraphNode {
  kind: "turn" | "finish" | "merge";
  x: number;
  y: number;
  row: number;
  asks: string[];
  vendor: Vendor | null;
  /** Failed or with refused actions. */
  red: boolean;
}

export interface GraphLayout {
  rows: GraphRow[];
  lanes: GraphLane[];
  segments: GraphSegment[];
  nodes: GraphNode[];
  laneCount: number;
  width: number;
  height: number;
  rowHeight: number;
  radius: number;
  hop: number;
}

const TERMINAL: ReadonlySet<DelegationStatus> = new Set([
  "done_unclaimed",
  "handed_back",
  "cancelled",
  "failed",
]);

const RANK: Record<RowKind, number> = { fork: 0, finish: 1, merge: 2 };

interface Item {
  d: DelegationView;
  num: number;
  accepted: number;
  finished: number | null;
  delivered: number | null;
  forkKey: string;
  mergeKey: string | null;
}

interface Event {
  kind: RowKind;
  time: number;
  num: number;
  items: Item[];
}

function askNumber(id: string): number {
  const n = Number.parseInt(id.slice(id.lastIndexOf("-") + 1), 10);
  return Number.isFinite(n) ? n : 0;
}

function parseTime(value: string | null | undefined): number | null {
  if (!value) return null;
  const t = Date.parse(value);
  return Number.isFinite(t) ? t : null;
}

function buildItem(d: DelegationView): Item {
  const num = askNumber(d.ask_id);
  // Records written before the timestamps existed are ordered by their number, one after the
  // other, each as fork, finish, merge.
  const accepted = parseTime(d.accepted_at) ?? num;
  const hasFinish = TERMINAL.has(d.status);
  const finished = hasFinish
    ? Math.max(accepted, parseTime(d.finished_at) ?? parseTime(d.started_at) ?? accepted)
    : null;
  const handedBack = d.delivered_at != null || d.status === "handed_back";
  const delivered =
    handedBack && finished !== null
      ? Math.max(finished, parseTime(d.delivered_at) ?? finished)
      : null;
  const member = d.parent.member;
  const forkKey =
    d.accepted_seq != null ? `s${d.accepted_seq}:${member}` : `a${d.ask_id}`;
  const mergeKey =
    delivered === null ? null : d.delivered_seq != null ? `d${d.delivered_seq}` : `a${d.ask_id}`;
  return { d, num, accepted, finished, delivered, forkKey, mergeKey };
}

function buildEvents(items: Item[]): Event[] {
  const events: Event[] = [];
  const forks = new Map<string, Event>();
  const merges = new Map<string, Event>();
  for (const item of items) {
    const fork = forks.get(item.forkKey);
    if (fork) {
      fork.items.push(item);
      fork.time = Math.min(fork.time, item.accepted);
      fork.num = Math.min(fork.num, item.num);
    } else {
      const created: Event = { kind: "fork", time: item.accepted, num: item.num, items: [item] };
      forks.set(item.forkKey, created);
      events.push(created);
    }
    if (item.finished !== null) {
      events.push({ kind: "finish", time: item.finished, num: item.num, items: [item] });
    }
    if (item.delivered !== null && item.mergeKey !== null) {
      const merge = merges.get(item.mergeKey);
      if (merge) {
        merge.items.push(item);
        merge.time = Math.max(merge.time, item.delivered);
        merge.num = Math.min(merge.num, item.num);
      } else {
        const created: Event = {
          kind: "merge",
          time: item.delivered,
          num: item.num,
          items: [item],
        };
        merges.set(item.mergeKey, created);
        events.push(created);
      }
    }
  }
  for (const e of events) e.items.sort((a, b) => a.num - b.num);
  events.sort((a, b) => a.time - b.time || RANK[a.kind] - RANK[b.kind] || a.num - b.num);
  return events;
}

/**
 * The lane of each delegation. Lanes 1..peak exist (peak: most lanes alive at once; a lane is
 * free again after its merge row). A fork picks the free lane with the fewest crossings (inner
 * lanes of other live delegations its fork line and its merge line pass); on a tie the
 * outermost, or the lane of the delegation it continues, so that what starts later sits inside
 * and what ends first sits innermost.
 */
function assignLanes(
  events: Event[],
  rowOf: Map<Event, number>,
  endRow: Map<string, number>,
): Map<string, number> {
  const forkRows = events.filter((e) => e.kind === "fork");
  // Peak number of lanes alive at the same time: lanes 1..peak exist, the first of a time goes
  // to the outermost one so that those starting later sit inside it.
  const alive: number[] = [];
  let peak = 0;
  for (const e of forkRows) {
    const r = rowOf.get(e) ?? 0;
    for (let i = alive.length - 1; i >= 0; i--) if ((alive[i] ?? 0) < r) alive.splice(i, 1);
    for (const item of e.items) alive.push(endRow.get(item.d.ask_id) ?? Infinity);
    peak = Math.max(peak, alive.length);
  }

  const laneOf = new Map<string, number>();
  const occupant: (string | null)[] = Array.from({ length: peak + 1 }, () => null);
  const isFree = (k: number, r: number): boolean => {
    const who = occupant[k];
    return who == null || (endRow.get(who) ?? Infinity) < r;
  };

  for (const e of forkRows) {
    const r = rowOf.get(e) ?? 0;
    // The one that stays longest goes first and so outermost; the one that ends first is
    // innermost, where its merge line crosses nothing.
    const order = [...e.items].sort(
      (a, b) =>
        (endRow.get(b.d.ask_id) ?? Infinity) - (endRow.get(a.d.ask_id) ?? Infinity) ||
        a.num - b.num,
    );
    for (const item of order) {
      const myEnd = endRow.get(item.d.ask_id) ?? Infinity;
      const pred = item.d.continue_from ? laneOf.get(item.d.continue_from) : undefined;
      let best = -1;
      let bestCost = Infinity;
      for (let k = 1; k <= peak; k++) {
        if (!isFree(k, r)) continue;
        let cost = 0;
        for (let j = 1; j < k; j++) {
          if (isFree(j, r)) continue;
          cost += 1; // the fork line crosses this lane
          const theirEnd = endRow.get(occupant[j] ?? "") ?? Infinity;
          if (Number.isFinite(myEnd) && theirEnd > myEnd) cost += 1; // and so does the merge
        }
        const better =
          cost < bestCost ||
          (cost === bestCost && (k === pred || (best !== pred && k > best)));
        if (better) {
          best = k;
          bestCost = cost;
        }
      }
      if (best < 0) best = peak; // cannot happen: the peak was counted with the same rule
      occupant[best] = item.d.ask_id;
      laneOf.set(item.d.ask_id, best);
    }
  }
  return laneOf;
}

export function layoutDelegationGraph(
  delegations: readonly DelegationView[],
  options: GraphOptions = {},
): GraphLayout {
  const rowHeight = options.rowHeight ?? 26;
  const laneWidth = options.laneWidth ?? 14;
  const radius = Math.min(options.radius ?? 5, laneWidth / 2);
  const padX = options.padX ?? 10;
  const hop = options.hop ?? 3;

  const items = delegations.map(buildItem);
  const events = buildEvents(items);

  const rowOf = new Map<Event, number>();
  events.forEach((e, i) => rowOf.set(e, i));
  const forkRow = new Map<string, number>();
  const finishRow = new Map<string, number>();
  const endRow = new Map<string, number>();
  for (const e of events) {
    const r = rowOf.get(e) ?? 0;
    for (const item of e.items) {
      const id = item.d.ask_id;
      if (e.kind === "fork") forkRow.set(id, r);
      else if (e.kind === "finish") finishRow.set(id, r);
      else endRow.set(id, r);
    }
  }

  const laneOf = assignLanes(events, rowOf, endRow);
  const laneCount = laneOf.size === 0 ? 0 : Math.max(...laneOf.values());
  const mainX = padX;
  const xOf = (lane: number): number => mainX + lane * laneWidth;

  // Rows: one text line per delegation of a fork or a merge.
  const rows: GraphRow[] = [];
  let top = 0;
  events.forEach((e, index) => {
    const lines = Math.max(1, e.items.length);
    const first = e.items[0];
    rows.push({
      index,
      kind: e.kind,
      asks: e.items.map((i) => i.d.ask_id),
      member: first?.d.parent.member ?? null,
      turn: first?.d.parent.turn ?? null,
      top,
      mid: top + rowHeight / 2,
      height: lines * rowHeight,
      lines,
    });
    top += lines * rowHeight;
  });
  const height = top;
  const byAsk = new Map(items.map((i) => [i.d.ask_id, i]));

  const lanes: GraphLane[] = [];
  for (const item of items) {
    const lane = laneOf.get(item.d.ask_id) ?? 1;
    const from = item.d.continue_from ?? null;
    lanes.push({
      ask: item.d.ask_id,
      vendor: item.d.target,
      lane,
      x: xOf(lane),
      continued: from !== null,
      continuedFrom: from !== null && byAsk.has(from) ? from : null,
    });
  }
  const laneByAsk = new Map(lanes.map((l) => [l.ask, l]));

  const segments: GraphSegment[] = [];
  const nodes: GraphNode[] = [];

  // Horizontal lines, to compute the hops: [x from, x to, y].
  const horizontals: [number, number, number][] = [];
  const midOf = (r: number): number => rows[r]?.mid ?? 0;

  for (const e of events) {
    const r = rowOf.get(e) ?? 0;
    const y = midOf(r);
    if (e.kind === "fork") {
      nodes.push({
        kind: "turn",
        x: mainX,
        y,
        row: r,
        asks: e.items.map((i) => i.d.ask_id),
        vendor: null,
        red: false,
      });
      for (const item of e.items) {
        const lane = laneByAsk.get(item.d.ask_id);
        if (!lane) continue;
        const pred = lane.continuedFrom ? laneByAsk.get(lane.continuedFrom) : undefined;
        const predAlive =
          pred !== undefined && pred.ask !== lane.ask && (endRow.get(pred.ask) ?? Infinity) > r;
        const x0 = predAlive && pred ? pred.x : mainX;
        const style: LineStyle = lane.continued ? "dashed" : "solid";
        segments.push({
          type: "fork",
          ask: lane.ask,
          vendor: lane.vendor,
          x0,
          x1: lane.x,
          y,
          style,
          from: predAlive && pred ? pred.ask : "main",
        });
        horizontals.push([x0, lane.x, y]);
      }
    } else if (e.kind === "finish") {
      const item = e.items[0];
      if (!item) continue;
      const lane = laneByAsk.get(item.d.ask_id);
      if (!lane) continue;
      nodes.push({
        kind: "finish",
        x: lane.x,
        y,
        row: r,
        asks: [item.d.ask_id],
        vendor: lane.vendor,
        red: item.d.status === "failed" || (item.d.denied_count ?? 0) > 0,
      });
    } else {
      nodes.push({
        kind: "merge",
        x: mainX,
        y,
        row: r,
        asks: e.items.map((i) => i.d.ask_id),
        vendor: null,
        red: false,
      });
      for (const item of e.items) {
        const lane = laneByAsk.get(item.d.ask_id);
        if (!lane) continue;
        segments.push({
          type: "merge",
          ask: lane.ask,
          vendor: lane.vendor,
          x0: mainX,
          x1: lane.x,
          y,
        });
        horizontals.push([mainX, lane.x, y]);
      }
    }
  }

  // Vertical lines of the lanes, split where the style changes.
  for (const item of items) {
    const id = item.d.ask_id;
    const lane = laneByAsk.get(id);
    const fr = forkRow.get(id);
    if (!lane || fr === undefined) continue;
    const y1 = midOf(fr) + radius;
    const mr = endRow.get(id);
    const y2 = mr !== undefined ? midOf(mr) - radius : height;
    const fin = finishRow.get(id);
    const live: LineStyle = lane.continued ? "dashed" : "solid";
    const cut = fin !== undefined ? midOf(fin) : null;
    const pieces: [number, number, LineStyle][] =
      cut !== null && cut > y1 && cut < y2
        ? [
            [y1, cut, live],
            [cut, y2, "faint"],
          ]
        : [[y1, y2, live]];
    for (const [a, b, style] of pieces) {
      if (b <= a) continue;
      const hops = horizontals
        .filter(([xa, xb, y]) => {
          return (
            lane.x > Math.min(xa, xb) && lane.x < Math.max(xa, xb) && y > a + hop && y < b - hop
          );
        })
        .map(([, , y]) => y)
        .sort((p, q) => p - q);
      segments.push({
        type: "lane",
        ask: id,
        vendor: lane.vendor,
        x: lane.x,
        y1: a,
        y2: b,
        style,
        hops,
      });
    }
  }

  if (rows.length > 0) {
    segments.unshift({
      type: "main",
      x: mainX,
      y1: midOf(0),
      y2: midOf(rows.length - 1),
    });
  }

  return {
    rows,
    lanes,
    segments,
    nodes,
    laneCount,
    width: mainX + laneCount * laneWidth + padX,
    height,
    rowHeight,
    radius,
    hop,
  };
}

/** SVG path data of one line segment; corners are quadratic curves of `layout.radius`. */
export function segmentPath(seg: GraphSegment, layout: GraphLayout): string {
  const r = layout.radius;
  const h = layout.hop;
  switch (seg.type) {
    case "main":
      return `M ${seg.x} ${seg.y1} V ${seg.y2}`;
    case "lane": {
      let d = `M ${seg.x} ${seg.y1}`;
      for (const y of seg.hops) {
        d += ` V ${y - h} A ${h} ${h} 0 0 1 ${seg.x} ${y + h}`;
      }
      return `${d} V ${seg.y2}`;
    }
    case "fork": {
      const dir = seg.x1 >= seg.x0 ? 1 : -1;
      return `M ${seg.x0} ${seg.y} H ${seg.x1 - dir * r} Q ${seg.x1} ${seg.y} ${seg.x1} ${seg.y + r}`;
    }
    case "merge":
      return `M ${seg.x1} ${seg.y - r} Q ${seg.x1} ${seg.y} ${seg.x1 - r} ${seg.y} H ${seg.x0}`;
  }
}
