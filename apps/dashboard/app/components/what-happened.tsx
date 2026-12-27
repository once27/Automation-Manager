import { Fragment } from "react";
import type { Story } from "../lib/story";
import { Card } from "./ui/card";
import { WorkerName, type WorkerNames } from "./worker-name";

// The border is a utility, because the card's own border is one too and would win over a component class.
const TONES: Record<Story["tone"], string | undefined> = {
  good: "good border-ok",
  bad: "alert border-bad",
  quiet: undefined,
};

/** What happened, first in one sentence, then how, then the recorded words as they are. */
export function WhatHappened({ story, names }: Readonly<{ story: Story; names: WorkerNames }>) {
  const { tone, told, lead, advice, reported } = story;
  return (
    <Card className={TONES[tone]}>
      <h2 className="eyebrow">What happened</h2>
      <p className="told" data-testid="told">
        {told}
      </p>
      {lead.length > 0 ? (
        <p className="lead">
          {lead.map((piece, index) => (
            <Fragment key={index}>
              {typeof piece === "string" ? piece : <WorkerName id={piece.worker} names={names} />}
            </Fragment>
          ))}
        </p>
      ) : null}
      {advice.length > 0 ? (
        <ul className="try">
          {advice.map((text) => (
            <li key={text}>{text}</li>
          ))}
        </ul>
      ) : null}
      {reported ? (
        <p className="quote">
          <span className="muted">{reported.by === "worker" ? "What the worker reported:" : "What the server recorded:"}</span>{" "}
          <code data-testid="reported-code">{reported.code}</code>{" "}
          {reported.message === null ? null : <span data-testid="reported-message">{reported.message}</span>}
        </p>
      ) : null}
    </Card>
  );
}
