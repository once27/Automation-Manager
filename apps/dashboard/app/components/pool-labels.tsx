import { labelValue } from "../lib/pools";
import { Value } from "./value";

/** A pool's labels, or "none". Free text of up to 100 characters: it wraps instead of widening what it stands in. */
export function PoolLabels({ labels }: Readonly<{ labels: Record<string, unknown> }>) {
  const entries = Object.entries(labels);
  if (entries.length === 0) {
    return (
      <span className="muted" data-testid="pool-no-labels">
        none
      </span>
    );
  }
  return (
    <ul className="max-w-xs wrap-break-word">
      {entries.map(([key, value]) => (
        <li key={key} data-testid="pool-label">
          {key}=<Value value={labelValue(value)} />
        </li>
      ))}
    </ul>
  );
}
