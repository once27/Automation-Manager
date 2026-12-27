import Link from "next/link";
import { NAMED_WORKERS, type Look } from "../lib/overview";
import { Badge } from "./ui/badge";
import { buttonVariants } from "./ui/button";
import { Card } from "./ui/card";

/** What needs a look, with the page to look at. Beyond the first few workers only their number is given. */
export function NeedsALook({ looks }: Readonly<{ looks: Look[] }>) {
  const workers = looks.filter(({ kind }) => kind === "worker");
  const left = workers.length - NAMED_WORKERS;
  const shown = [...workers.slice(0, NAMED_WORKERS), ...looks.filter(({ kind }) => kind === "jobs")];

  return (
    <Card className="alert border-bad">
      <h2>Needs a look</h2>
      <ul className="rows">
        {shown.map(({ kind, what, detail, href, action }, index) => (
          <li key={index}>
            <Badge tone={kind === "worker" ? "warn" : "danger"}>{kind === "worker" ? "Worker" : "Jobs"}</Badge>
            <div>
              <b data-testid="look">{what}</b>
              {detail === null ? null : <span className="sub">{detail}</span>}
            </div>
            <Link className={buttonVariants()} href={href}>
              {action}
            </Link>
          </li>
        ))}
      </ul>
      {left > 0 ? (
        <p>
          <Link href="/workers" data-testid="looks-more">
            {`and ${left} more ${left === 1 ? "worker" : "workers"}`}
          </Link>
        </p>
      ) : null}
    </Card>
  );
}
