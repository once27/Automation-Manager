import { slotView } from "../lib/fleet";

/** One box per job slot, lit when busy. Decoration: the numbers are always written beside it. */
export function Slots({
  active,
  max,
  className,
}: Readonly<{ active: number | null; max: number | null; className: "slots" | "pips" }>) {
  const { boxes, busy } = slotView(active, max);
  return (
    <span className={className} aria-hidden="true">
      {Array.from({ length: boxes }, (_, index) => (
        <span key={index} className={index < busy ? "slot busy" : "slot"} />
      ))}
    </span>
  );
}
