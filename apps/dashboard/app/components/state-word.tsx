import type { ReactNode } from "react";

const TONES = {
  neutral: "state-word",
  info: "state-word state-info",
  success: "state-word state-good",
  warn: "state-word state-warn",
  unknown: "state-word state-unknown",
};

/** A state as a word with a dot in its colour. The word always says it; the colour comes from a closed set. */
export function StateWord({ tone, testid, children }: Readonly<{ tone: keyof typeof TONES; testid: string; children: ReactNode }>) {
  return (
    <span className={TONES[tone]} data-testid={testid}>
      {children}
    </span>
  );
}
