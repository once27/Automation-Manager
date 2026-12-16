// Copied from shadcn/ui (new-york-v4) and cut down: one outline style, no `asChild`. Links take
// `buttonVariants()` as their class. No "use client" here, so server components can use it.
import { cva } from "class-variance-authority";
import type { ComponentProps } from "react";
import { cn } from "../../lib/utils";

export const buttonVariants = cva(
  "inline-flex shrink-0 items-center justify-center gap-2 rounded-lg border border-control bg-card px-3 py-1 text-xs font-medium whitespace-nowrap text-fg hover:bg-soft",
);

export function Button({ className, type = "button", ...props }: ComponentProps<"button">) {
  return <button data-slot="button" type={type} className={cn(buttonVariants(), className)} {...props} />;
}
