"use client"; // Holds what came of a change to a row above the list, because the row itself can go away

import { createContext, useContext, useState, type ReactNode } from "react";
import type { Answer, Offer } from "../lib/actions";
import { aboutSession } from "../lib/browser-sessions";
import { aboutKey, withAnswer, type KeyAnswer } from "../lib/key-form";
import { Actions } from "./actions";
import { Outcome } from "./form-parts";

const Tell = createContext<((id: string, answer: Answer | null) => void) | null>(null);

/**
 * The answers of the keys in `children`, one for each key, the newest first. The list shows only so many keys and puts
 * those that ended last, and it is not there at all while it cannot be read. So this is drawn in every case, and at the
 * same place. The answers are only in the state of this component, until the person leaves the page.
 * The list of browser sessions uses it for its rows too.
 */
export function KeyAnswers({ children, testid = "key-answers" }: Readonly<{ children: ReactNode; testid?: string }>) {
  const [answers, setAnswers] = useState<KeyAnswer[]>([]);
  const [tell] = useState(() => (id: string, answer: Answer | null) => setAnswers((before) => withAnswer(before, id, answer)));
  return (
    <>
      <div className="actions" data-testid={testid}>
        {answers.map(({ id, answer }) => (
          <Outcome key={id} answer={answer} />
        ))}
      </div>
      <Tell value={tell}>{children}</Tell>
    </>
  );
}

/** The buttons of one key. An answer that comes when its row is gone is told all the same. */
export function KeyActions({
  id,
  name,
  prefix,
  offers,
}: Readonly<{ id: string; name: string; prefix: string | null; offers: Offer[] | null }>) {
  const tell = useContext(Tell);
  return <Actions offers={offers} onAnswer={tell ? (answer) => tell(id, answer && aboutKey(name, prefix, answer)) : undefined} />;
}

/** The buttons of one browser session in the list. */
export function SessionActions({ id, name, offers }: Readonly<{ id: string; name: string; offers: Offer[] | null }>) {
  const tell = useContext(Tell);
  return <Actions offers={offers} onAnswer={tell ? (answer) => tell(id, answer && aboutSession(name, answer)) : undefined} />;
}
