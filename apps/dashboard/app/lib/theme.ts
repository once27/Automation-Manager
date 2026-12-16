// The light/dark choice. No runtime imports, so tests can load this file directly.
//
// With no stored choice the stylesheet follows the system, also without JavaScript. A choice is kept in
// localStorage and put on <html data-theme>; only the two exact words below are ever applied.

export type Theme = "light" | "dark";

export function isTheme(value: unknown): value is Theme {
  return value === "light" || value === "dark";
}

/** The theme the button switches to: the opposite of the one in effect. `chosen` is <html data-theme>. */
export function nextTheme(chosen: unknown, systemDark: boolean): Theme {
  const current = isTheme(chosen) ? chosen : systemDark ? "dark" : "light";
  return current === "dark" ? "light" : "dark";
}

export const THEME_STORAGE_KEY = "theme";

/**
 * Runs in <head> before the first paint, so a stored choice does not flash. It is a constant string: nothing
 * from a request or from the API is ever put into it. A future Content-Security-Policy has to allow it by hash.
 */
export const THEME_SCRIPT = `(function(){try{var t=localStorage.getItem("${THEME_STORAGE_KEY}");if(t==="light"||t==="dark")document.documentElement.setAttribute("data-theme",t)}catch(e){}})()`;
