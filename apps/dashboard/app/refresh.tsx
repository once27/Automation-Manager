"use client";

import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useTransition } from "react";
import { refreshesItself, startAutoRefresh } from "./lib/refresh-logic";

/**
 * Re-renders the server components every 5 s. A tick is skipped while the tab is hidden or while the
 * previous refresh is still pending, and a hidden tab that becomes visible refreshes at once. Some pages do
 * not refresh (`refreshesItself`).
 */
export function AutoRefresh() {
  const router = useRouter();
  const idle = !refreshesItself(usePathname());
  const [isPending, startTransition] = useTransition();
  // The interval callback must see the current value, not the one from the render that created it.
  const pending = useRef(false);
  useEffect(() => {
    pending.current = isPending;
  }, [isPending]);

  useEffect(() => {
    if (idle) return;
    return startAutoRefresh({
      visibility: () => document.visibilityState,
      pending: () => pending.current,
      refresh: () => startTransition(() => router.refresh()),
      setInterval: (callback, ms) => setInterval(callback, ms),
      clearInterval: (handle) => clearInterval(handle as ReturnType<typeof setInterval>),
      addVisibilityListener: (callback) => document.addEventListener("visibilitychange", callback),
      removeVisibilityListener: (callback) => document.removeEventListener("visibilitychange", callback),
    });
  }, [router, idle]);
  return null;
}
