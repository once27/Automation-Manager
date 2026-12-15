import type { Problem } from "../lib/api";

export function ProblemPanel({ problem }: Readonly<{ problem: Problem }>) {
  return (
    <section className="problem" role="alert">
      <p>
        <strong data-testid="problem-kind">{problem.kind}</strong>
      </p>
      <p>{problem.message}</p>
      {problem.code ? <p>Error code: {problem.code}</p> : null}
      {problem.requestId ? <p>Request ID: {problem.requestId}</p> : null}
    </section>
  );
}
