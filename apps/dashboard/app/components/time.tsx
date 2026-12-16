import { formatUtc, relative, secondsSince } from "../lib/format";
import { Value } from "./value";

/** How long ago, over the absolute time in UTC. A value that is not a timestamp is shown as it is. */
export function Time({ value, now }: Readonly<{ value: string | null; now: number }>) {
  const seconds = secondsSince(value, now);
  const utc = formatUtc(value);
  if (value === null || seconds === null || utc === null) return <Value value={value} />;
  return (
    <time dateTime={value} title={value}>
      {relative(seconds)}
      <span className="sub">{utc}</span>
    </time>
  );
}
