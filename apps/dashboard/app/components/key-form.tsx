"use client"; // Keeps what is typed while the page refreshes, and holds a new key until the person has stored it

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import {
  KEY_LOST,
  LONGEST_DAYS,
  NEW_KEY,
  keyChoices,
  readKey,
  scopeWords,
  secretOf,
  type KeyText,
} from "../lib/key-form";
import { Field, Outcome, Wrong, useSend } from "./form-parts";
import { Button } from "./ui/button";

/**
 * Makes an API key. The key itself is only in the state of this component: never in an address, a cookie, the
 * browser's storage or anything the server draws. `offered` is what this person may give; it is empty, and `may` is
 * false, also while it is not known who is logged in. A key that is shown stays then too.
 */
export function KeyForm({ may, offered }: Readonly<{ may: boolean; offered: string[] }>) {
  const id = useId();
  const [text, setText] = useState(NEW_KEY);
  const [wrong, setWrong] = useState<string[]>([]);
  const [secret, setSecret] = useState<string | null>(null);
  const { sending, answer, setAnswer, submit } = useSend();

  // Going to another page of the dashboard ends this component. Another website or a reload does not have to: the
  // browser may keep the whole page to go back to.
  // A key that was asked for before that is not shown either.
  const left = useRef(0);
  useEffect(() => {
    const forget = () => {
      left.current += 1;
      flushSync(() => setSecret(null));
    };
    window.addEventListener("pagehide", forget);
    return () => window.removeEventListener("pagehide", forget);
  }, []);

  if (secret !== null) return <NewSecret secret={secret} onStored={() => setSecret(null)} />;
  if (!may && text.name === "" && answer === null) return null;

  const set = (changes: Partial<KeyText>) => {
    if (!sending) setText({ ...text, ...changes });
  };

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (sending) return;
    const read = readKey(text, offered);
    setWrong("wrong" in read ? read.wrong : []);
    setAnswer(null); // it was about the key before this one
    if ("wrong" in read) return;
    const before = left.current;
    const reply = await submit("/actions/keys", read.key);
    if (reply === null) return;
    const made = reply.answer.outcome === "done" && left.current === before ? secretOf(reply.raw) : undefined;
    if (made !== undefined) {
      setSecret(made);
      setText(NEW_KEY);
      return;
    }
    setAnswer(reply.answer.outcome === "done" || reply.answer.outcome === "unknown" ? KEY_LOST : reply.answer);
  }

  return (
    <form className="form" data-testid="key-form" aria-busy={sending} onSubmit={(event) => void onSubmit(event)}>
      <p className="warn" data-testid="key-once">
        The key is shown once, right here, after you make it. Have a safe place ready for it: when you leave or reload this
        page it is gone, and nobody can show it again.
      </p>
      <Field id={`${id}-name`} label="Name" hint="Say which program uses it, so that others know what stops if it is revoked.">
        <input
          id={`${id}-name`}
          aria-describedby={`${id}-name-hint`}
          autoComplete="off"
          value={text.name}
          readOnly={sending}
          onChange={(event) => set({ name: event.target.value })}
        />
      </Field>
      <fieldset className="choices">
        <legend>What it may do</legend>
        {keyChoices(offered).map(({ can, label }) => (
          <label key={can} className="tick">
            <input type="radio" value={can} checked={text.can === can} onChange={() => set({ can })} />
            {label}
          </label>
        ))}
      </fieldset>
      {text.can === "scopes" ? (
        <fieldset className="choices">
          <legend>Choose what it may do</legend>
          {offered.map((scope) => (
            <label key={scope} className="tick">
              <input
                type="checkbox"
                value={scope}
                checked={text.scopes.includes(scope)}
                onChange={(event) =>
                  set({ scopes: event.target.checked ? [...text.scopes, scope] : text.scopes.filter((one) => one !== scope) })
                }
              />
              {`${scopeWords(scope)} (${scope})`}
            </label>
          ))}
        </fieldset>
      ) : null}
      <Field
        id={`${id}-days`}
        label="Ends after how many days"
        hint={`From 1 to ${LONGEST_DAYS}. Every key made here has an end; make another one before that.`}
      >
        <input
          id={`${id}-days`}
          aria-describedby={`${id}-days-hint`}
          inputMode="numeric"
          autoComplete="off"
          value={text.days}
          readOnly={sending}
          onChange={(event) => set({ days: event.target.value })}
        />
      </Field>
      <Wrong lines={wrong} />
      <Outcome answer={answer} />
      <div className="answers">
        <Button type="submit" kind="main" aria-disabled={sending}>
          {sending ? "Being sent" : "Make the key"}
        </Button>
      </div>
    </form>
  );
}

function NewSecret({ secret, onStored }: Readonly<{ secret: string; onStored: () => void }>) {
  const title = useId();
  const panel = useRef<HTMLDivElement>(null);
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  useEffect(() => panel.current?.focus(), []);

  async function copy() {
    try {
      await navigator.clipboard.writeText(secret);
      setCopied("yes");
    } catch {
      setCopied("no"); // no permission, or an address without https
    }
  }

  return (
    <div className="question" ref={panel} role="group" aria-labelledby={title} tabIndex={-1}>
      <h2 id={title}>Done: this is the new key</h2>
      <p>Store it now. When you leave or reload this page it is gone, and nobody can show it again.</p>
      <code className="secret">{secret}</code>
      {copied ? (
        <p role="status">
          {copied === "yes" ? "Copied. Paste it into its safe place before you go on." : "It could not be copied. Select it and copy it by hand."}
        </p>
      ) : null}
      <div className="answers">
        <Button kind="main" onClick={() => void copy()}>Copy the key</Button>
        <Button onClick={onStored}>I have stored it, hide it</Button>
      </div>
    </div>
  );
}
