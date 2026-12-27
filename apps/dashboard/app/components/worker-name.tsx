import Link from "next/link";
import { isUuid, shortId } from "../lib/format";

/** The names that are known, by worker id. */
export type WorkerNames = Readonly<Record<string, string>>;

/** A worker as a link: its name, or its short id when the name is not known. */
export function WorkerName({ id, names }: Readonly<{ id: string | null; names: WorkerNames }>) {
  if (id === null) return <>a worker</>;
  const text = Object.hasOwn(names, id) ? names[id] : shortId(id);
  return isUuid(id) ? <Link href={`/workers/${id}`}>{text}</Link> : <>{text}</>;
}
