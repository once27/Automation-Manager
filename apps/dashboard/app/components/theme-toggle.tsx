"use client"; // Changes the document and localStorage

import { useLayoutEffect } from "react";
import { THEME_STORAGE_KEY, isTheme, nextTheme } from "../lib/theme";
import { Button } from "./ui/button";

/** Takes no props. Without JavaScript it does nothing and the stylesheet follows the system. */
export function ThemeToggle() {
  // The head script covers pages the server draws. A missing job or worker, and a page that threw, arrive as
  // an empty shell that the browser fills in, where that script never runs, so the choice is applied here too.
  useLayoutEffect(() => {
    try {
      const stored = localStorage.getItem(THEME_STORAGE_KEY);
      if (isTheme(stored)) document.documentElement.setAttribute("data-theme", stored);
    } catch {
      // Storage is blocked: the page follows the system.
    }
  }, []);

  function toggle() {
    const root = document.documentElement;
    const theme = nextTheme(root.getAttribute("data-theme"), window.matchMedia("(prefers-color-scheme: dark)").matches);
    root.setAttribute("data-theme", theme);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // Storage is blocked: the choice holds until the page is reloaded.
    }
  }
  return <Button onClick={toggle}>Light / dark</Button>;
}
