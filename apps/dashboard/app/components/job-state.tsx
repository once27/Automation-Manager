import { statusTone, statusWord, type Tone } from "../lib/format";
import { cn } from "../lib/utils";
import { Value } from "./value";

// The API's text only selects an entry, as in `StatusPill`.
const CLASSES: Record<Tone, string> = {
  neutral: "job-quiet",
  info: "job-going",
  success: "job-good",
  warn: "job-late",
  danger: "job-bad",
  unknown: "job-odd",
};

/** The state of a job or of an attempt: a word with a dot. The word is always there, so colour never tells it alone. */
export function JobState({ status, testid }: Readonly<{ status: string | null; testid?: string }>) {
  return (
    <span className={cn("job-state", CLASSES[statusTone(status, "job")])} data-testid={testid}>
      <Value value={statusWord(status)} />
    </span>
  );
}
