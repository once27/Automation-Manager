import { tileColour, tileLetter } from "../lib/tile";
import { cn } from "../lib/utils";

const COLOURS = ["tile-1", "tile-2", "tile-3", "tile-4", "tile-5", "tile-6"];

/** A workflow's mark. It only helps the eye, so the name must stand beside it. */
export function Tile({ name, size }: Readonly<{ name: string | null; size?: "small" | "large" }>) {
  const known = name ?? "";
  return (
    <span className={cn("tile", COLOURS[tileColour(known) - 1], size)} aria-hidden="true">
      {tileLetter(known)}
    </span>
  );
}
