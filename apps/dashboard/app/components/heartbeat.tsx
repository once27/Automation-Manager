import type { Heartbeat } from "../lib/format";

/** The shape beside a heartbeat. The words next to it say the same, so colour is never the only signal. */
export function beatState(beat: Heartbeat, silent: boolean): "fresh" | "silent" | "stale" | "never" {
  if (silent) return "silent";
  if (beat.stale) return "stale";
  return beat.valid ? "fresh" : "never";
}
