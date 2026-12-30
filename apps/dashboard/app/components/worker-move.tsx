"use client"; // Keeps the chosen worker while the page refreshes, and moves it once

import { useId, useState, type FormEvent } from "react";
import { moveTold, takesOut, type Movable } from "../lib/pool-form";
import { Field, Outcome, useSend } from "./form-parts";
import { Button } from "./ui/button";

/**
 * Puts a worker into this pool or takes it out. `workers` is null while they cannot be read. The choice keeps the pool
 * the worker was in when it was chosen, so that a refresh cannot turn "put in" into "take out" under the button.
 */
export function WorkerMove({
  pool,
  workers,
  may,
}: Readonly<{ pool: string; workers: Movable[] | null; may: boolean }>) {
  const id = useId();
  const [chosen, setChosen] = useState<Movable | null>(null);
  const { sending, answer, setAnswer, submit } = useSend();
  if (!may && chosen === null && answer === null) return null;

  const now = workers?.find((worker) => worker.id === chosen?.id);
  const moved = chosen !== null && now !== undefined && now.from !== chosen.from && !sending;
  const listed = workers ?? [];
  const choices = chosen === null || now ? listed : [chosen, ...listed];
  const groups = [
    { label: "In this pool", workers: choices.filter(({ from }) => takesOut(from, pool)) },
    { label: "In no pool", workers: choices.filter(({ from }) => from === null) },
    { label: "In another pool", workers: choices.filter(({ from }) => from !== null && !takesOut(from, pool)) },
  ];

  function choose(worker: Movable | null) {
    if (sending) return;
    setAnswer(null);
    setChosen(worker);
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (sending || chosen === null || moved) return;
    const reply = await submit(`/actions/pools/${pool}/workers`, { worker: chosen.id, from: chosen.from });
    if (reply === null) return;
    setChosen(null);
    setAnswer(reply.answer);
  }

  return (
    <form className="form" data-testid="worker-move" aria-busy={sending} onSubmit={(event) => void onSubmit(event)}>
      <Field id={`${id}-worker`} label="Move a worker" hint="Choose one in this pool to take it out, or any other to put it in.">
        <select
          id={`${id}-worker`}
          aria-describedby={`${id}-worker-hint`}
          value={chosen?.id ?? ""}
          onChange={(event) => choose(choices.find((worker) => worker.id === event.target.value) ?? null)}
        >
          <option value="">Choose a worker</option>
          {groups.map((group) =>
            group.workers.length > 0 ? (
              <optgroup key={group.label} label={group.label}>
                {group.workers.map((worker) => (
                  <option key={worker.id} value={worker.id}>
                    {worker.name}
                  </option>
                ))}
              </optgroup>
            ) : null,
          )}
        </select>
      </Field>
      {chosen ? (
        <div>
          {moveTold(chosen, pool).map((line) => (
            <p key={line}>{line}</p>
          ))}
        </div>
      ) : null}
      {moved ? (
        <p className="warn" role="status">
          Somebody moved this worker after you chose it.
        </p>
      ) : null}
      <Outcome answer={answer} />
      {chosen ? (
        <div className="answers">
          {moved && now ? (
            <Button onClick={() => choose(now)}>Look at it again</Button>
          ) : (
            <Button kind="main" type="submit" aria-disabled={sending}>
              {sending ? "Being sent" : takesOut(chosen.from, pool) ? "Take it out of this pool" : "Put it into this pool"}
            </Button>
          )}
          <Button aria-disabled={sending} onClick={() => choose(null)}>
            Leave it as it is
          </Button>
        </div>
      ) : null}
    </form>
  );
}
