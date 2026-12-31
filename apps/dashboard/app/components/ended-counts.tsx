import Link from "next/link";
import { whole } from "../lib/format";
import { overviewPath, type Window } from "../lib/overview";
import type { Span } from "../lib/timeline";
import type { EndedJobs } from "../lib/types";
import { cn } from "../lib/utils";

/** How the jobs of the last hour, or of the last day, ended. */
export function EndedCounts({ counts, ended, span }: Readonly<{ counts: EndedJobs; ended: Window; span: Span }>) {
  const shown = [
    { name: "succeeded", count: counts.succeeded, text: "Succeeded", status: "SUCCEEDED", tone: "" },
    { name: "failed", count: counts.failed, text: "Failed", status: "FAILED", tone: "bad" },
    { name: "timed-out", count: counts.timed_out, text: "Timed out", status: "TIMED_OUT", tone: "late" },
  ];
  return (
    <div className="ov-ended">
      {shown.map(({ name, count, text, status, tone }) => (
        <Link key={name} href={`/jobs?status=${status}`} prefetch={false} title={`${text} in the last ${ended === "1h" ? "hour" : "24 hours"}. Opens all jobs in this state.`}>
          <b className={cn("display", count > 0 && tone)} data-testid={`ended-${name}`}>
            {whole(count)}
          </b>
          {text}
        </Link>
      ))}
      <nav className="filters" aria-label="Count the jobs that ended in">
        {(["1h", "24h"] as const).map((window) => (
          <Link
            key={window}
            href={overviewPath({ ended: window, span })}
            aria-current={window === ended ? "page" : undefined}
            prefetch={false}
            scroll={false}
          >
            {window === "1h" ? "Last hour" : "24 h"}
          </Link>
        ))}
      </nav>
    </div>
  );
}
