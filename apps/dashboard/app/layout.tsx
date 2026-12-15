import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import "./globals.css";
import { AutoRefresh } from "./refresh";

export const metadata: Metadata = {
  title: { default: "BrowserFleet", template: "%s | BrowserFleet" },
  description: "BrowserFleet read-only operations dashboard.",
};

// The root layout fetches nothing and cannot throw on API data, so no global-error.tsx is needed: app/error.tsx
// (which renders inside this layout and keeps the navigation) catches everything the pages can throw.
export default function RootLayout({ children }: Readonly<{ children: ReactNode }>) {
  return (
    <html lang="en">
      <body>
        <header className="top">
          <strong>BrowserFleet</strong>
          <nav aria-label="Main">
            <Link href="/">Overview</Link>
            <Link href="/jobs">Jobs</Link>
            <Link href="/workers">Workers</Link>
          </nav>
        </header>
        <AutoRefresh />
        <main>{children}</main>
      </body>
    </html>
  );
}
