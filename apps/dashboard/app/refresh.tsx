"use client";

import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useSyncExternalStore, useTransition } from "react";
import { Button } from "./components/ui/button";
import { createPauseStore, refreshesItself, startAutoRefresh } from "./lib/refresh-logic";

const pause = createPauseStore(() => localStorage);

/**
 * Takes no props. Says how the page is kept current, with the button that stops and starts it, and re-renders
 * the server components every 5 s. A tick is skipped while the tab is hidden or while the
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
  // The server cannot know the choice, so it draws the page as not paused.
  const paused = useSyncExternalStore(pause.subscribe, pause.paused, () => false);

  useEffect(() => {
    if (idle || paused) return;
    return startAutoRefresh({
      visibility: () => document.visibilityState,
      pending: () => pending.current,
      refresh: () => startTransition(() => router.refresh()),
      setInterval: (callback, ms) => setInterval(callback, ms),
      clearInterval: (handle) => clearInterval(handle as ReturnType<typeof setInterval>),
      addVisibilityListener: (callback) => document.addEventListener("visibilitychange", callback),
      removeVisibilityListener: (callback) => document.removeEventListener("visibilitychange", callback),
    });
  }, [router, idle, paused]);

  function toggle() {
    pause.set(!paused);
    // What is shown may be old by now.
    if (paused) startTransition(() => router.refresh());
  }

  return (
    <span className="ticks">
      <span className={paused ? "live off" : "live"} aria-hidden="true" />
      <span role="status">{paused ? "Refresh is paused" : "Refreshes every 5 s"}</span>
      <Button onClick={toggle} aria-label={paused ? "Resume auto-refresh" : "Pause auto-refresh"}>
        {paused ? "Resume" : "Pause"}
      </Button>
    </span>
  );
}
