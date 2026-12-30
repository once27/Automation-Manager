import { StateWord } from "./state-word";
import { Value } from "./value";

/** Enabled or disabled in a word. Null means the API did not say, which is not the same as disabled. */
export function EnabledBadge({ enabled, testid }: Readonly<{ enabled: boolean | null; testid: string }>) {
  return (
    <StateWord tone={enabled === null ? "unknown" : enabled ? "success" : "neutral"} testid={testid}>
      <Value value={enabled === null ? null : enabled ? "Enabled" : "Disabled"} />
    </StateWord>
  );
}
