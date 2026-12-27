// What the forms have in common. Only client components use this file, so it needs no "use client" of its own.

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { createFormSender, type Answer, type Reply } from "../lib/actions";

/**
 * Sends a form, once at a time; null for a click while one is on its way. The page is drawn again after every answer,
 * and every 5 seconds: what is typed and answered lives in the form's own state, so that does not touch it.
 */
export function useSend() {
  const router = useRouter();
  const [send] = useState(() => createFormSender((path, init) => fetch(path, init)));
  const [sending, setSending] = useState(false);
  const [answer, setAnswer] = useState<Answer | null>(null);

  async function submit(path: string, body: Record<string, unknown>): Promise<Reply | null> {
    const sent = send({ path, body });
    if (sent === null) return null;
    setAnswer(null);
    setSending(true);
    const reply = await sent;
    setSending(false);
    router.refresh();
    return reply;
  }
  return { sending, answer, setAnswer, submit };
}

/** The control has the id `id`, and `aria-describedby` with `<id>-hint`. It has no `name`: nothing typed gets into an address. */
export function Field({ id, label, hint, children }: Readonly<{ id: string; label: string; hint: string; children: ReactNode }>) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {children}
      <p className="note" id={`${id}-hint`}>
        {hint}
      </p>
    </div>
  );
}

/** What has to be corrected before anything is sent. */
export function Wrong({ lines }: Readonly<{ lines: string[] }>) {
  if (lines.length === 0) return null;
  return (
    <div className="warn" role="alert">
      {lines.map((line) => (
        <p key={line}>{line}</p>
      ))}
    </div>
  );
}

/** What came of it. It takes the focus, so that it is read out. */
export function Outcome({ answer, children }: Readonly<{ answer: Answer | null; children?: ReactNode }>) {
  const said = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (answer) said.current?.focus();
  }, [answer]);
  if (!answer) return null;
  return (
    <p className={answer.outcome === "done" ? "outcome" : "outcome warn"} ref={said} role="status" tabIndex={-1}>
      {answer.message} {answer.login ? <a href={answer.login}>Log in again</a> : null}
      {children}
    </p>
  );
}
