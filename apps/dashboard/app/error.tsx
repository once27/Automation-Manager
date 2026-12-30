"use client"; // Error boundaries must be Client Components

/**
 * Backstop for anything a page throws that the parsing in lib/guards.ts did not prevent. It renders inside the
 * root layout, so the navigation stays. It never shows `error.message`: in development that is the raw server
 * message, and the digest is enough to find the entry in the server log.
 */
export default function ErrorPage({ error, retry }: Readonly<{ error: unknown; retry: () => void }>) {
  const digest =
    typeof error === "object" && error !== null && "digest" in error && typeof error.digest === "string"
      ? error.digest
      : undefined;
  return (
    <div className="page">
      <h1 className="mt-6">Something went wrong</h1>
      <section className="problem" role="alert">
        <p>This page could not be displayed. The rest of the dashboard still works.</p>
        {digest ? <p>Reference: {digest}</p> : null}
        <button type="button" onClick={() => retry()}>
          Try again
        </button>
      </section>
    </div>
  );
}
