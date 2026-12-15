import { isMissing, show } from "../lib/format";

/**
 * A displayed value, or a dash for one that is missing. The dash is hidden from screen readers and followed
 * by visually hidden text, because a bare "—" is announced as nothing or as "em dash".
 */
export function Value({ value }: Readonly<{ value: string | number | null | undefined }>) {
  if (!isMissing(value)) return <>{show(value)}</>;
  return (
    <>
      <span aria-hidden="true">—</span>
      <span className="visually-hidden">not available</span>
    </>
  );
}

/** "left / right" with each side shown as a Value. */
export function Ratio({ left, right }: Readonly<{ left: number | null; right: number | null }>) {
  return (
    <>
      <Value value={left} /> / <Value value={right} />
    </>
  );
}
