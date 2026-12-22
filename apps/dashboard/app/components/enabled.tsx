import { Badge } from "./ui/badge";
import { Value } from "./value";

/** Enabled or disabled as a pill. Null means the API did not say, which is not the same as disabled. */
export function EnabledBadge({ enabled, testid }: Readonly<{ enabled: boolean | null; testid: string }>) {
  return (
    <Badge tone={enabled === null ? "unknown" : enabled ? "success" : "neutral"} data-testid={testid}>
      <Value value={enabled === null ? null : enabled ? "Enabled" : "Disabled"} />
    </Badge>
  );
}
