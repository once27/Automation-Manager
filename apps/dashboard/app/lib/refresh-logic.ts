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

export const PAUSE_KEY = "bf-refresh-paused";

type PauseStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/**
 * Whether somebody has paused the auto-refresh, kept in this browser so that it holds after a reload. Where storage is
 * blocked it holds until the page is loaded again. `storage` is asked each time, because asking for it can throw.
 */
export function createPauseStore(storage: () => PauseStorage) {
  let unsaved: boolean | null = null;
  const listeners = new Set<() => void>();
  return {
    paused(): boolean {
      if (unsaved !== null) return unsaved;
      try {
        return storage().getItem(PAUSE_KEY) === "1";
      } catch {
        return false;
      }
    },
    set(paused: boolean): void {
      try {
        if (paused) storage().setItem(PAUSE_KEY, "1");
        else storage().removeItem(PAUSE_KEY);
        unsaved = null;
      } catch {
        unsaved = paused;
      }
      for (const listener of listeners) listener();
    },
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
  };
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
