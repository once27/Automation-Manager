// The decision behind AutoRefresh, kept free of React so it can be tested without a browser.
// No runtime imports, so tests can load this file directly.

export const REFRESH_INTERVAL_MS = 5_000;

/**
 * Whether the page at this path refreshes itself. The login page has nothing to refresh, every render of a log
 * asks for a link to the file, which is audited, and a result is loaded only when somebody asks for it.
 */
export function refreshesItself(path: string): boolean {
  return path !== "/login" && !/^\/jobs\/[^/]+\/(?:log|result)(?:\/|$)/.test(path);
}

export type RefresherDeps = {
  visibility: () => string;
  pending: () => boolean;
  refresh: () => void;
};

/**
 * A refresh is started only when the tab is visible and the previous refresh has finished, so a slow
 * API cannot pile up requests. Returning to a visible tab refreshes immediately instead of waiting up
 * to one interval for stale numbers.
 */
export function createRefresher(deps: RefresherDeps) {
  function refreshIfIdle(): void {
    if (deps.visibility() === "visible" && !deps.pending()) deps.refresh();
  }
  return { onTick: refreshIfIdle, onVisibilityChange: refreshIfIdle };
}

export type RefreshEnvironment = RefresherDeps & {
  setInterval: (callback: () => void, ms: number) => unknown;
  clearInterval: (handle: unknown) => void;
  addVisibilityListener: (callback: () => void) => void;
  removeVisibilityListener: (callback: () => void) => void;
};

/**
 * Starts the 5 s tick and the visibility listener and returns the function that stops both. The browser
 * objects are passed in so the wiring (what is started, and that all of it is undone) can be tested.
 */
export function startAutoRefresh(environment: RefreshEnvironment): () => void {
  const refresher = createRefresher(environment);
  const handle = environment.setInterval(refresher.onTick, REFRESH_INTERVAL_MS);
  environment.addVisibilityListener(refresher.onVisibilityChange);
  return () => {
    environment.clearInterval(handle);
    environment.removeVisibilityListener(refresher.onVisibilityChange);
  };
}
