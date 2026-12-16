import Link from "next/link";
import { reasonCounts } from "../lib/fleet";
import { formatDuration, isUuid, secondsSince, shortId } from "../lib/format";
import type { JobSummary } from "../lib/types";
import { Badge } from "./ui/badge";
import { Card } from "./ui/card";
import { Value } from "./value";

/**
 * The oldest queued job and why jobs wait, both from the queued list (oldest first). `capped` means the list
 * is full, so the reason counts are of its first `limit` jobs only.
 */
export function Waiting({
  queued,
  now,
  capped,
  limit,
}: Readonly<{ queued: JobSummary[]; now: number; capped: boolean; limit: number }>) {
  const oldest = queued[0];
  const reasons = reasonCounts(queued);
  const age = oldest ? secondsSince(oldest.created_at, now) : null;

  return (
    <div className="split">
      <Card>
        <h2 className="eyebrow">Oldest queued job</h2>
        {oldest ? (
          <>
            <div className="huge">
              <Value value={age === null ? null : formatDuration(age)} />
            </div>
            <p className="note">since it was created</p>
            <p>
              {isUuid(oldest.id) ? (
                <Link className="mono" href={`/jobs/${oldest.id}`}>
                  {shortId(oldest.id)}
                </Link>
              ) : (
                <span className="mono">{shortId(oldest.id)}</span>
              )}{" "}
              · <Value value={oldest.workflow_name} /> <Value value={oldest.workflow_version} />{" "}
              <Badge>QUEUED</Badge>
            </p>
          </>
        ) : (
          <p>No jobs waiting</p>
        )}
      </Card>
      <Card>
        <h2>Why jobs are waiting</h2>
        {reasons.map(({ label, count }) => (
          <div className="reason" key={label}>
            <span data-testid="reason-label">{label}</span>
            <span className="meter" aria-hidden="true">
              <span style={{ width: `${Math.round((count / queued.length) * 100)}%` }} />
            </span>
            <b data-testid="reason-count">{capped ? `${count}+` : count}</b>
          </div>
        ))}
        {reasons.length === 0 ? <p>Nothing is queued.</p> : null}
        {capped ? <p className="note">{`Counted among the oldest ${limit} queued jobs.`}</p> : null}
      </Card>
    </div>
  );
}
