// The rules for a job's stored files. A file comes from a run on some web site, so nothing it says about itself is
// believed: its type, its name and its largest size are fixed here. No imports, so tests can load this file directly.

export type FileKind = "screenshot" | "log" | "trace";

type Rules = { contentType: string; inline: boolean; ending: string; maxBytes: number };

/** The sizes are the API's own limits (`artifacts/storage.py` and `artifacts/kinds.py`). */
export const FILE_RULES: Record<FileKind, Rules> = {
  screenshot: { contentType: "image/png", inline: true, ending: "screenshot.png", maxBytes: 10 * 1024 ** 2 },
  log: { contentType: "text/plain; charset=utf-8", inline: false, ending: "log.txt", maxBytes: 1024 ** 2 },
  trace: { contentType: "application/zip", inline: false, ending: "trace.zip", maxBytes: 50 * 1024 ** 2 },
};

/** The kind of an artifact, or null for one this dashboard does not know and therefore never passes on. */
export function fileKind(type: string | null): FileKind | null {
  return type !== null && Object.hasOwn(FILE_RULES, type) ? (type as FileKind) : null;
}

/** The headers of a file. The ones for every answer of the route are in next.config.ts. `jobId` must be a UUID. */
export function fileHeaders(kind: FileKind, jobId: string): Record<string, string> {
  const { contentType, inline, ending } = FILE_RULES[kind];
  return {
    "Content-Type": contentType,
    "Content-Disposition": `${inline ? "inline" : "attachment"}; filename="job-${jobId.slice(0, 8)}-${ending}"`,
    "Cache-Control": "private, no-store",
  };
}

/** Every reason the job page can show. The address holds only the word; the texts are fixed here. */
export const FILE_PROBLEMS = {
  "no-right":
    "Your access does not include recordings (Playwright traces), because they can hold passwords and cookies. It needs the extra right “trace:read”. Ask whoever runs BrowserFleet for you.",
  restricted:
    "The screenshot is restricted like the result, because it shows the same page. It needs the right “result:read”. Ask whoever runs BrowserFleet for you.",
  gone: "This file has expired and is no longer stored.",
  storage: "The file could not be fetched from storage. Please try again in a minute.",
  api: "BrowserFleet did not give out the file. Please try again in a minute.",
  again: "Files are only opened from this page. Open the file again here.",
} as const;

/**
 * For somebody without the right to a trace. When the job's results are restricted the API asks for two rights and does
 * not say which one is missing.
 */
export function traceRefused(restricted: boolean): string {
  return restricted
    ? "You cannot open this recording (Playwright trace). It needs two rights, and at least one is missing: “trace:read”, because it can hold passwords and cookies, and “result:read”, because the results of this workflow version are restricted. Ask whoever runs BrowserFleet for you."
    : FILE_PROBLEMS["no-right"];
}

export type FileProblem = keyof typeof FILE_PROBLEMS;

export function isFileProblem(value: unknown): value is FileProblem {
  return typeof value === "string" && Object.hasOwn(FILE_PROBLEMS, value);
}

/**
 * Whether another website caused this request. Opening a file writes an audit entry, so a picture tag on some page
 * must not be able to. Browsers set the header themselves; without it the caller is no browser, or an old one.
 */
export function isFromElsewhere(secFetchSite: string | null): boolean {
  return secFetchSite !== null && secFetchSite !== "same-origin" && secFetchSite !== "none";
}

/** What `first` and `reader` hold, broken off with an error once it is more than `maxBytes`. `stop` ends the source. */
export function cappedStream(
  first: Uint8Array,
  reader: { read: () => Promise<{ done: boolean; value?: Uint8Array }> },
  maxBytes: number,
  stop: () => void,
): ReadableStream<Uint8Array> {
  let total = 0;
  function pass(controller: ReadableStreamDefaultController<Uint8Array>, part: Uint8Array): void {
    total += part.byteLength;
    if (total <= maxBytes) return controller.enqueue(part);
    stop();
    controller.error(new Error("A stored file is larger than its kind allows."));
  }
  return new ReadableStream<Uint8Array>({
    start: (controller) => pass(controller, first),
    async pull(controller) {
      try {
        const { done, value } = await reader.read();
        if (done || value === undefined) controller.close();
        else pass(controller, value);
      } catch {
        // Not the error itself, which is logged: it could name the storage.
        controller.error(new Error("A stored file was cut off."));
      }
    },
    cancel: () => stop(),
  });
}
