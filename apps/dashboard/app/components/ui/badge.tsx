// Copied from shadcn/ui (new-york-v4) and cut down: no `asChild` (so no radix-ui), and the variants are the
// dashboard's status tones. Every class name is written in full, because Tailwind builds only what it can read.
import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";
import { cn } from "../../lib/utils";

// The dot and the border mean a pill is never told apart by colour alone.
export const badgeVariants = cva(
  "inline-flex w-fit shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold tracking-wide whitespace-nowrap before:size-1.5 before:rounded-full before:bg-current before:content-['']",
  {
    variants: {
      tone: {
        neutral: "border-control bg-soft text-muted",
        info: "border-info bg-info-bg text-info",
        success: "border-ok bg-ok-bg text-ok",
        warn: "border-warn bg-warn-bg text-warn",
        danger: "border-bad bg-bad-bg text-bad",
        unknown: "border-dashed border-control bg-soft text-muted",
      },
    },
    defaultVariants: { tone: "neutral" },
  },
);

export function Badge({ className, tone, ...props }: ComponentProps<"span"> & VariantProps<typeof badgeVariants>) {
  return <span data-slot="badge" className={cn(badgeVariants({ tone }), className)} {...props} />;
}
