// Copied from shadcn/ui (new-york-v4) and cut down: a quiet style and a main one, no `asChild`. Links take
// `buttonVariants()` as their class. No "use client" here, so server components can use it.
import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";
import { cn } from "../../lib/utils";

export const buttonVariants = cva(
  "inline-flex min-h-8 shrink-0 items-center justify-center gap-2 rounded-lg border px-3.5 py-1 text-[13px] font-semibold whitespace-nowrap no-underline hover:underline",
  {
    variants: { kind: { quiet: "border-transparent bg-soft text-fg", main: "border-ink bg-ink text-on-ink" } },
    defaultVariants: { kind: "quiet" },
  },
);

export function Button({ className, kind, type = "button", ...props }: ComponentProps<"button"> & VariantProps<typeof buttonVariants>) {
  return <button data-slot="button" type={type} className={cn(buttonVariants({ kind }), className)} {...props} />;
}
