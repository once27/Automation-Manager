import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import { Account } from "./components/account";
import { MainNav } from "./components/main-nav";
import { ThemeToggle } from "./components/theme-toggle";
import "./globals.css";
import { THEME_SCRIPT } from "./lib/theme";
import { AutoRefresh } from "./refresh";

export const metadata: Metadata = {
  title: { default: "BrowserFleet", template: "%s | BrowserFleet" },
  description: "BrowserFleet operations dashboard.",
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
          <Link className="brand" href="/">
            <svg width="26" height="22" viewBox="0 0 26 22" aria-hidden="true">
              <rect className="fill-control opacity-55" x="8" y="1" width="17" height="12" rx="2.6" />
              <rect className="fill-control" x="4.5" y="4.5" width="17" height="12" rx="2.6" />
              <rect className="fill-ink" x="1" y="8.5" width="17" height="12.5" rx="2.6" />
              <rect className="fill-card" x="3.4" y="11" width="12.2" height="1.7" rx="0.85" />
            </svg>
            BrowserFleet
          </Link>
          <MainNav />
          <span className="top-right">
            <span className="ticks">
              <span className="live" aria-hidden="true" />
              Refreshes every 5 s
            </span>
            <Account />
            <ThemeToggle />
          </span>
        </header>
        <AutoRefresh />
        <main>{children}</main>
      </body>
    </html>
  );
}
