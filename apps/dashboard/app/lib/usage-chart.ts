// The shapes of the worker page's charts: numbers in, SVG path text out. No runtime imports, so tests can load
// this file directly. Times come from the API (`as_of`), so the clock of this server does not matter.

import type { UsageBucket, UsageHistory } from "./types";

export const CHART_WIDTH = 600;
export const CHART_HEIGHT = 100;

export type UsageChart = {
  average: string;
  highest: string;
  area: string;
  gaps: Array<{ x: number; width: number }>;
  gapSeconds: number;
  /** The mean of the averages and the highest value; null when there is no reading at all. */
  numbers: { average: number; highest: number } | null;
};

type Reading = { average: number | null; highest: number | null };
type Point = { at: number; average: number; highest: number };

/**
 * One chart, `top` being the value at its upper edge. A line runs only through buckets that follow each other;
 * what lies between is a gap. A stretch under half a bucket at either end is no gap: the next sample is just not due.
 */
export function usageChart(history: UsageHistory, read: (bucket: UsageBucket) => Reading, top: number): UsageChart {
  const end = Date.parse(history.as_of);
  const start = end - history.window_seconds * 1000;
  const size = history.bucket_seconds * 1000;
  const x = (time: number) => ((Math.min(end, Math.max(start, time)) - start) / (end - start)) * CHART_WIDTH;
  const y = (value: number) => CHART_HEIGHT - (Math.min(value, top) / top) * CHART_HEIGHT;
  const at = (time: number, value: number) => `${x(time).toFixed(1)} ${y(value).toFixed(1)}`;

  const points: Point[] = [];
  for (const bucket of history.items) {
    const { average, highest } = read(bucket);
    const time = Date.parse(bucket.from);
    const known = average ?? highest;
    if (known === null || time >= end || time + size <= start) continue;
    points.push({ at: time, average: known, highest: highest ?? known });
  }
  points.sort((a, b) => a.at - b.at);

  const runs: Point[][] = [];
  for (const point of points) {
    const run = runs.at(-1);
    const previous = run?.at(-1);
    if (run && previous && point.at - previous.at < size * 1.5) run.push(point);
    else runs.push([point]);
  }

  const chart: UsageChart = { average: "", highest: "", area: "", gaps: [], gapSeconds: 0, numbers: null };
  const gap = (from: number, to: number) => {
    if (to - from < size / 2) return;
    chart.gaps.push({ x: Number(x(from).toFixed(1)), width: Number((x(to) - x(from)).toFixed(1)) });
    chart.gapSeconds += (to - from) / 1000;
  };
  let covered = start;
  for (const run of runs) {
    const [first, last] = [run[0], run[run.length - 1]];
    const until = last.at + size;
    // The last value is held to the end of its bucket, so that a single one is a line too.
    const line = (key: "average" | "highest") =>
      `${run.map((point, index) => `${index === 0 ? "M" : "L"}${at(point.at, point[key])}`).join("")}L${at(until, last[key])}`;
    chart.average += line("average");
    chart.highest += line("highest");
    chart.area += `${line("average")}L${at(until, 0)}L${at(first.at, 0)}Z`;
    gap(covered, Math.max(start, first.at));
    covered = Math.min(end, until);
  }
  gap(covered, end);

  if (points.length > 0) {
    chart.numbers = {
      average: points.reduce((sum, point) => sum + point.average, 0) / points.length,
      highest: Math.max(...points.map((point) => point.highest)),
    };
  }
  return chart;
}
