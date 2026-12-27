import type { NextRequest } from "next/server";
import { FILE_PROBLEMS, fileHeaders, isFromElsewhere, type FileProblem } from "../../../../lib/files";
import { isUuid } from "../../../../lib/format";
import { plain } from "../../../../lib/replies";
import { openStoredFile } from "../../../../lib/stored-file";

const STATUS: Record<FileProblem, number> = {
  "no-right": 403,
  restricted: 403,
  gone: 404,
  storage: 502,
  api: 502,
  again: 403,
};

/** A path of this dashboard. It stays relative: without login nothing says under which name the browser came. */
function sendTo(path: string): Response {
  return new Response(null, { status: 303, headers: { Location: path, "Cache-Control": "no-store" } });
}

/**
 * One file of a job, passed on from storage. next.config.ts adds the headers that keep a hostile file from running
 * at the dashboard's address; it has to, because Next drops a route's own Content-Security-Policy when that file
 * sets one for the path.
 */
export async function GET(request: NextRequest, { params }: RouteContext<"/jobs/[id]/files/[artifact]">) {
  const { id, artifact } = await params;
  const missing = () => plain(404, "This file is not here. It has expired, or it is not a file of this job.");
  // Only the plain spelling of the path is sure to match the rule for the headers.
  if (!isUuid(id) || !isUuid(artifact) || request.nextUrl.pathname !== `/jobs/${id}/files/${artifact}`) return missing();

  // Somebody who opened the file goes back to the job page, which says what happened. A picture tag gets the status.
  const opened = (request.headers.get("sec-fetch-dest") ?? "document") === "document";
  const refuse = (problem: FileProblem) =>
    opened ? sendTo(`/jobs/${id}?file=${problem}`) : plain(STATUS[problem], FILE_PROBLEMS[problem]);
  if (isFromElsewhere(request.headers.get("sec-fetch-site"))) return refuse("again");

  const found = await openStoredFile(id, artifact, request.signal);
  if (found.ok) return new Response(found.file.body, { headers: fileHeaders(found.file.kind, id) });
  const { failure } = found;
  if (failure.problem === "missing") return missing();
  if ("loginHref" in failure) return opened ? sendTo(failure.loginHref) : plain(401, "Your session has ended.");
  return refuse(failure.problem);
}

/** Next would answer HEAD by running GET, which asks for a link and so writes an audit entry. */
export function HEAD() {
  return new Response(null, { status: 405, headers: { Allow: "GET", "Cache-Control": "no-store" } });
}
