import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { NewPool } from "../../components/pool-form";
import { ProblemPanel } from "../../components/problem";
import { reader } from "../../lib/session";

export const metadata: Metadata = { title: "New pool" };

export default async function NewPoolPage() {
  const { mode, person } = await reader();
  if (mode.kind === "key") notFound(); // without login there are no changes
  if (mode.kind === "misconfigured") return <ProblemPanel problem={{ kind: "config", message: mode.message }} />;
  const may = person !== null && person.scopes.includes("pool:write");
  return (
    <>
      <div className="page-head">
        <p className="crumbs worker-crumbs">
          <Link href="/pools">Pools</Link> / New
        </p>
        <h1>New pool</h1>
        <p className="say">A pool is a group of workers with labels and a limit of its own. Jobs can ask for it.</p>
      </div>
      <div className="split">
        <section className="pane" aria-label="The new pool">
          <NewPool may={may} />
          {may ? null : (
            <p data-testid="look-only">
              {person === null
                ? "It is not known who is logged in, so no pool can be made now."
                : `Your role (${person.role}) can look, not change.`}
            </p>
          )}
        </section>
        <aside aria-label="What happens then">
          <h2 className="display pool-aside">Making a pool stops and moves nothing.</h2>
          <p>It starts empty. Its page opens the way to put workers into it, one at a time.</p>
          <p>A worker is in one pool at most. Jobs that a worker has go on when it is moved.</p>
          <p>A job that asks for a pool waits until one of the pool’s workers has room, also while the pool is empty.</p>
        </aside>
      </div>
    </>
  );
}
