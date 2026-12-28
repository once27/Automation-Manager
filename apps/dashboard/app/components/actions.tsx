"use client"; // Asks before it changes something, sends it once, and tells what came of it

import { useRouter } from "next/navigation";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { createSender, movedOn, type Answer, type Offer } from "../lib/actions";
import { Button } from "./ui/button";

/**
 * Buttons that change something. The page is drawn again every 5 seconds; what is open, being sent or answered lives
 * here, so that does not touch it. `offers` is null while the page cannot find out what is so now: then there are no
 * buttons, and what is open stays. The question stays as it was when it was opened, because what it says is what the
 * person agrees to, and it says when the page shows something else by now.
 * `onAnswer`: for a place that can go away while the page stays. The answer is then given to it and not shown here; null
 * takes back the last one.
 */
export function Actions({
  offers,
  onAnswer,
}: Readonly<{ offers: Offer[] | null; onAnswer?: (answer: Answer | null) => void }>) {
  const router = useRouter();
  const [open, setOpen] = useState<Offer | null>(null);
  const [ticked, setTicked] = useState(false);
  const [sending, setSending] = useState(false);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const tell = onAnswer ?? setAnswer;
  const [send] = useState(() => createSender((path, init) => fetch(path, init)));
  const root = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const result = useRef<HTMLParagraphElement>(null);
  const title = useId();
  const consequences = useId();

  // The question takes the focus, not its button: Enter pressed once more must not agree to it.
  useEffect(() => {
    if (open) panel.current?.focus();
  }, [open]);
  useEffect(() => {
    if (answer) result.current?.focus();
  }, [answer]);

  function ask(offer: Offer) {
    if (sending) return;
    tell(null);
    setTicked(false);
    setOpen(offer);
  }

  function close() {
    if (sending || !open) return;
    const button = root.current?.querySelector<HTMLElement>(`[data-action="${open.id}"]`);
    setOpen(null);
    (button ?? root.current)?.focus();
  }

  async function confirm() {
    if (!open) return;
    const sent = send(open, ticked);
    if (!sent) return; // one is on its way, or the box is not ticked
    setSending(true);
    const got = await sent;
    setSending(false);
    if (got.followUp && open.followUp) {
      setTicked(false);
      setOpen(open.followUp);
    } else {
      setOpen(null);
      tell(got);
    }
    router.refresh();
  }

  function onKeyDown(event: KeyboardEvent) {
    if (event.key === "Escape") close();
  }

  const moved = open !== null && !sending && movedOn(open, offers);

  return (
    <div className="actions" ref={root} tabIndex={-1} onKeyDown={onKeyDown}>
      {offers?.map((offer) => (
        <Button
          key={offer.id}
          data-action={offer.id}
          aria-expanded={open?.id === offer.id}
          aria-disabled={sending}
          onClick={() => ask(offer)}
        >
          {offer.label}
        </Button>
      ))}
      {open ? (
        <div
          className="question"
          ref={panel}
          role="group"
          aria-labelledby={title}
          aria-describedby={consequences}
          aria-busy={sending}
          tabIndex={-1}
        >
          <h2 id={title}>{open.question}</h2>
          <div id={consequences}>
            {open.told.map((line) => (
              <p key={line}>{line}</p>
            ))}
          </div>
          {moved ? (
            <p className="warn" role="status">
              The state has changed since you were asked. Close this and look again.
            </p>
          ) : null}
          {open.tick ? (
            <label className="tick">
              <input
                type="checkbox"
                checked={ticked}
                aria-disabled={sending}
                onChange={(event) => {
                  if (!sending) setTicked(event.target.checked);
                }}
              />
              {open.tick}
            </label>
          ) : null}
          <div className="answers">
            {/* A disabled button would lose the focus, so while it is being sent a click only does nothing. */}
            <Button
              className={open.bad ? "border-bad text-bad" : undefined}
              aria-disabled={sending || (open.tick !== undefined && !ticked)}
              onClick={() => void confirm()}
            >
              {sending ? "Being sent" : open.confirm}
            </Button>
            {open.instead ? (
              <Button aria-disabled={sending} onClick={() => open.instead && ask(open.instead)}>
                {`${open.instead.label} instead`}
              </Button>
            ) : null}
            <Button aria-disabled={sending} onClick={close}>
              Leave it as it is
            </Button>
          </div>
        </div>
      ) : null}
      {answer ? (
        <p className={answer.outcome === "done" ? "outcome" : "outcome warn"} ref={result} role="status" tabIndex={-1}>
          {answer.message} {answer.login ? <a href={answer.login}>Log in again</a> : null}
        </p>
      ) : null}
    </div>
  );
}
