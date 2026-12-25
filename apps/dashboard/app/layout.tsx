import type { Metadata } from "next";
import type { ReactNode } from "react";
import { Account } from "./components/account";
import { MainNav } from "./components/main-nav";
import { ThemeToggle } from "./components/theme-toggle";
import "./globals.css";
import { THEME_SCRIPT } from "./lib/theme";
import { AutoRefresh } from "./refresh";

export const metadata: Metadata = {
  title: { default: "BrowserFleet", template: "%s | BrowserFleet" },
  description: "BrowserFleet read-only operations dashboard.",
};

// The root layout cannot throw on API data, so no global-error.tsx is needed: app/error.tsx (which renders inside
// this layout and keeps the navigation) catches everything the pages can throw. It asks the API one thing, and only
// when login is on: who is logged in (Account).
export default function RootLayout({ children }: Readonly<{ children: ReactNode }>) {
  return (
    // The head script may set data-theme before React takes over, so this one element's attributes may differ.
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body>
        <header className="top">
          <div className="wrap">
            <span className="brand">
              <span className="mark">
                <svg
                  width="18"
                  height="18"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M3 11l18-8-8 18-2-8z" />
                </svg>
              </span>
              BrowserFleet
            </span>
            <MainNav />
            <span className="top-right">
              <span className="ticks">Refreshes every 5 s</span>
              <Account />
              <ThemeToggle />
            </span>
          </div>
        </header>
        <AutoRefresh />
        <main className="wrap">{children}</main>
      </body>
    </html>
  );
}
