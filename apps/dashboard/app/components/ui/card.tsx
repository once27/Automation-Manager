// Copied from shadcn/ui (new-york-v4) and cut down to the container; `as` picks the element.
import type { HTMLAttributes } from "react";
import { cn } from "../../lib/utils";

export function Card({
  as: Element = "section",
  className,
  ...props
}: HTMLAttributes<HTMLElement> & { as?: "section" | "div" }) {
  return (
    <Element
      data-slot="card"
      className={cn("min-w-0 rounded-2xl border border-line bg-card p-5 shadow-card", className)}
      {...props}
    />
  );
}
