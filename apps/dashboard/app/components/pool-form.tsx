"use client"; // Keeps what is typed about a pool while the page refreshes, and sends it once

import Link from "next/link";
import { useId, useState, type FormEvent } from "react";
import {
  NEW_POOL,
  POOL_LOST,
  keepTyped,
  poolText,
  readNewPool,
  readPoolEdit,
  storedPool,
  type PoolChanged,
  type PoolMade,
  type PoolText,
  type StoredPool,
} from "../lib/pool-form";
import { Field, Outcome, Wrong, useSend } from "./form-parts";
import { Button } from "./ui/button";

type InputsProps = Readonly<{ text: PoolText; onText: (text: PoolText) => void; sending: boolean }>;

function Inputs({ text, onText, sending }: InputsProps) {
  const id = useId();
  const set = (field: keyof PoolText) => (event: { target: { value: string } }) => onText({ ...text, [field]: event.target.value });
  return (
    <>
      <Field id={`${id}-description`} label="Description" hint="What the pool is for. It can stay empty.">
        <textarea
          id={`${id}-description`}
          aria-describedby={`${id}-description-hint`}
          rows={3}
          value={text.description}
          readOnly={sending}
          onChange={set("description")}
        />
      </Field>
      <Field
        id={`${id}-labels`}
        label="Labels"
        hint="One on each line, as name=value, such as tier=fast. A job can ask for a pool with certain labels."
      >
        <textarea
          id={`${id}-labels`}
          aria-describedby={`${id}-labels-hint`}
          rows={4}
          spellCheck={false}
          value={text.labels}
          readOnly={sending}
          onChange={set("labels")}
        />
      </Field>
      <Field
        id={`${id}-limit`}
        label="Jobs at the same time"
        hint="At most this many jobs run on the pool’s workers at once. Lowering it stops nothing: jobs that run go on, and new ones wait until there is room."
      >
        <input
          id={`${id}-limit`}
          aria-describedby={`${id}-limit-hint`}
          inputMode="numeric"
          autoComplete="off"
          value={text.limit}
          readOnly={sending}
          onChange={set("limit")}
        />
      </Field>
    </>
  );
}

/** `may` is false also while it is not known who is logged in. Then what was begun stays. */
export function NewPool({ may }: Readonly<{ may: boolean }>) {
  const id = useId();
  const [text, setText] = useState(NEW_POOL);
  const [wrong, setWrong] = useState<string[]>([]);
  const [made, setMade] = useState<string | null>(null);
  const { sending, answer, setAnswer, submit } = useSend();
  const begun = answer !== null || Object.values(text).some((typed) => typed !== "");
  if (!may && !begun) return null;

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (sending) return;
    const read = readNewPool(text);
    setWrong("wrong" in read ? read.wrong : []);
    setAnswer(null); // it was about the pool before this one
    if ("wrong" in read) return;
    const reply = await submit("/actions/pools", read.fields);
    if (reply === null) return;
    if (reply.answer.outcome === "done") {
      setText(NEW_POOL);
      setMade((reply.raw as PoolMade).id ?? null);
    }
    setAnswer(reply.answer.outcome === "unknown" ? POOL_LOST : reply.answer);
  }

  return (
    <form className="form" data-testid="pool-form" aria-busy={sending} onSubmit={(event) => void onSubmit(event)}>
      <Field
        id={`${id}-name`}
        label="Name"
        hint="Jobs ask for the pool by this name. It cannot be changed later, and a pool cannot be deleted."
      >
        <input
          id={`${id}-name`}
          aria-describedby={`${id}-name-hint`}
          autoComplete="off"
          value={text.name}
          readOnly={sending}
          onChange={(event) => setText({ ...text, name: event.target.value })}
        />
      </Field>
      <Inputs text={text} onText={setText} sending={sending} />
      <Wrong lines={wrong} />
      <Outcome answer={answer}>
        {answer?.outcome === "done" && made !== null ? <Link href={`/pools/${made}`}>Open its page to put workers into it</Link> : null}
      </Outcome>
      <div className="answers">
        <Button kind="main" type="submit" aria-disabled={sending}>
          {sending ? "Being sent" : "Make the pool"}
        </Button>
      </div>
    </form>
  );
}

/**
 * Changes a pool. `now` is what the page read last, null while it cannot. The form keeps the pool and the version from
 * the moment it was opened: the version of a later refresh would save old text over somebody else's change.
 */
export function ChangePool({ id, now, may }: Readonly<{ id: string; now: StoredPool | null; may: boolean }>) {
  const [opened, setOpened] = useState<StoredPool | null>(null);
  const [text, setText] = useState(NEW_POOL);
  const [conflict, setConflict] = useState<StoredPool | null>(null);
  const [wrong, setWrong] = useState<string[]>([]);
  const { sending, answer, setAnswer, submit } = useSend();

  function open(pool: StoredPool) {
    setOpened(pool);
    setText(poolText(pool));
    setConflict(null);
    setWrong([]);
    setAnswer(null);
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (sending || opened === null) return;
    const read = readPoolEdit(text, opened);
    setWrong("wrong" in read ? read.wrong : []);
    if ("wrong" in read) return;
    const reply = await submit(`/actions/pools/${id}`, { etag: opened.etag, edit: read.edit });
    if (reply === null) return;
    const sent = (reply.raw as PoolChanged | undefined)?.stored;
    const stored = storedPool(sent, sent?.etag);
    if (reply.answer.outcome === "done") setOpened(null);
    if (stored) {
      setText(keepTyped(text, opened, stored));
      setOpened(stored);
    }
    setConflict(stored);
    setAnswer(reply.answer);
  }

  if (opened === null) {
    return (
      <div className="actions">
        {may && now ? (
          <Button data-action="change-pool" onClick={() => open(now)}>
            Change this pool
          </Button>
        ) : null}
        <Outcome answer={answer} />
      </div>
    );
  }
  return (
    <form className="form" data-testid="pool-form" aria-busy={sending} onSubmit={(event) => void onSubmit(event)}>
      <h2>Change this pool</h2>
      <Inputs text={text} onText={setText} sending={sending} />
      {now && now.etag !== opened.etag && !sending ? (
        <p className="warn" role="status">
          This pool has changed since you opened this form, by somebody else or by an earlier save of yours. If you save, you are shown what is stored now first.
        </p>
      ) : null}
      <Wrong lines={wrong} />
      <Outcome answer={answer} />
      {conflict ? <StoredNow pool={conflict} /> : null}
      <div className="answers">
        <Button kind="main" type="submit" aria-disabled={sending}>
          {sending ? "Being sent" : conflict ? "Save mine" : "Save"}
        </Button>
        <Button
          aria-disabled={sending}
          onClick={() => {
            if (sending) return;
            setOpened(null);
            setAnswer(null); // it speaks of a form that is still open
          }}
        >
          Leave it as it is
        </Button>
      </div>
    </form>
  );
}

function StoredNow({ pool }: Readonly<{ pool: StoredPool }>) {
  const { description, labels, limit } = poolText(pool);
  return (
    <div className="quote">
      <h3>Stored now</h3>
      <dl>
        <dt>Description</dt>
        <dd className="whitespace-pre-wrap">{description || "none"}</dd>
        <dt>Labels</dt>
        <dd className="whitespace-pre-wrap">{labels || "none"}</dd>
        <dt>Jobs at the same time</dt>
        <dd>{limit}</dd>
      </dl>
    </div>
  );
}
