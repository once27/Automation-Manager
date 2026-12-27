import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { NewPool } from "../../components/pool-form";
import { ProblemPanel } from "../../components/problem";
import { Card } from "../../components/ui/card";
import { reader } from "../../lib/session";

export const metadata: Metadata = { title: "New pool" };

export default async function NewPoolPage() {
  const { mode, person } = await reader();
  if (mode.kind === "key") notFound(); // without login there are no changes
  if (mode.kind === "misconfigured") return <ProblemPanel problem={{ kind: "config", message: mode.message }} />;
  const may = person !== null && person.scopes.includes("pool:write");
  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/pools">Pools</Link> / New
      </p>
      <h1>New pool</h1>
      <p className="muted">
        A pool is a group of workers with labels and a limit of its own. Jobs can ask for it. Making one stops and moves nothing.
      </p>
      <Card>
        <NewPool may={may} />
        {may ? null : (
          <p data-testid="look-only">
            {person === null
              ? "It is not known who is logged in, so no pool can be made now."
              : `Your role (${person.role}) can look, not change.`}
          </p>
        )}
      </Card>
    </>
  );
}
