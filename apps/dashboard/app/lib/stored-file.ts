import "server-only";
import { apiGet } from "./api";
import { FILE_RULES, cappedStream, fileKind, type FileKind, type FileProblem } from "./files";
import { parseArtifactPage, parseDownloadUrl } from "./guards";

// Fetches a job's file for the browser. The signed link to it is a secret that works for minutes: it stays in this
// file, in no answer, message or log. Asking for one writes an audit entry, so only a person opening a file may
// lead here, never a page that refreshes itself.

const FIRST_BYTE_MS = 10_000;

export type StoredFile = { kind: FileKind; attemptId: string | null; body: ReadableStream<Uint8Array> };
export type FileFailure =
  /** Not a file of this job, or of a kind that is not passed on. No link was asked for. */
  | { problem: "missing" }
  | { problem: "session"; loginHref: string }
  | { problem: FileProblem };

const failure = (value: FileFailure): { ok: false; failure: FileFailure } => ({ ok: false, failure: value });

/** Both ids must be UUIDs. `signal` ends the transfer. With `only`, any other kind is missing. */
export async function openStoredFile(
  jobId: string,
  artifactId: string,
  signal: AbortSignal,
  only?: FileKind,
): Promise<{ ok: true; file: StoredFile } | { ok: false; failure: FileFailure }> {
  // The job's own list decides whether the file belongs to it, and gives its kind.
  const list = await apiGet(`/api/v1/jobs/${jobId}/artifacts`, {}, parseArtifactPage);
  if (!list.ok) {
    if (list.problem.kind === "not_found") return failure({ problem: "missing" });
    const { loginHref } = list.problem;
    return failure(loginHref ? { problem: "session", loginHref } : { problem: "api" });
  }
  const id = artifactId.toLowerCase();
  const artifact = list.data.items.find((item) => item.id === id);
  const kind = fileKind(artifact?.artifact_type ?? null);
  if (!artifact || kind === null || (only !== undefined && kind !== only)) return failure({ problem: "missing" });

  const link = await apiGet(`/api/v1/artifacts/${id}/download-url`, {}, parseDownloadUrl);
  if (!link.ok) {
    const { kind: why, code, loginHref } = link.problem;
    if (loginHref) return failure({ problem: "session", loginHref });
    if (why === "forbidden" && kind === "trace") return failure({ problem: "no-right" });
    if (why === "forbidden" && kind === "screenshot") return failure({ problem: "restricted" });
    if (why === "not_found") return failure({ problem: "gone" });
    return failure({ problem: code === "ARTIFACT_STORAGE_UNAVAILABLE" ? "storage" : "api" });
  }

  const transfer = new AbortController();
  const stop = () => transfer.abort();
  if (signal.aborted) stop();
  signal.addEventListener("abort", stop, { once: true });
  const timer = setTimeout(stop, FIRST_BYTE_MS);
  try {
    // No credential goes along, and a redirect could lead anywhere.
    const answer = await fetch(link.data, { cache: "no-store", redirect: "error", signal: transfer.signal });
    if (answer.status !== 200 || answer.body === null) {
      stop();
      return failure({ problem: answer.status === 404 ? "gone" : "storage" });
    }
    // Said before anything is sent, if storage gives the size; the stream below counts in any case.
    if (Number(answer.headers.get("content-length")) > FILE_RULES[kind].maxBytes) {
      stop();
      return failure({ problem: "storage" });
    }
    const reader = answer.body.getReader();
    const { value } = await reader.read();
    const body = cappedStream(value ?? new Uint8Array(), reader, FILE_RULES[kind].maxBytes, stop);
    return { ok: true, file: { kind, attemptId: artifact.attempt_id, body } };
  } catch {
    stop();
    return failure({ problem: "storage" });
  } finally {
    clearTimeout(timer);
  }
}
