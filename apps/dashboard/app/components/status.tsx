import { statusTone, statusWord, type StatusKind } from "../lib/format";
import { Badge } from "./ui/badge";
import { Value } from "./value";

/** A status as a pill, a job's in words. The text is always shown; the colour comes from a closed set. */
export function StatusPill({
  status,
  kind,
  testid,
}: Readonly<{ status: string | null; kind: StatusKind; testid?: string }>) {
  return (
    <Badge tone={statusTone(status, kind)} data-testid={testid}>
      <Value value={statusWord(status, kind)} />
    </Badge>
  );
}
