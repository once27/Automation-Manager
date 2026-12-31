import { cn } from "../lib/utils";

/** The number of an entry of "Needs you". It stands again at the worker the entry is about. */
export type PinMark = { n: number; tone: "bad" | "warn"; /** On the entry that is filled red. */ top: boolean; what: string };

export function Pin({ mark, small = false }: Readonly<{ mark: PinMark; small?: boolean }>) {
  return (
    <span className={cn("ov-pin", mark.tone, small && "small")} title={small ? `${mark.n}. ${mark.what}` : undefined}>
      {mark.n}
    </span>
  );
}
