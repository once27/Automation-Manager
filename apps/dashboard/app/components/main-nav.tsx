"use client"; // usePathname, to mark the current section

import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/", text: "Overview" },
  { href: "/jobs", text: "Jobs" },
  { href: "/workers", text: "Workers" },
  { href: "/pools", text: "Pools" },
  { href: "/sessions", text: "Sessions" },
  { href: "/workflows", text: "Workflows" },
  { href: "/settings", text: "Settings" },
];

/** Takes no props: a client component's props are serialised into the page, and this one needs no data. */
export function MainNav() {
  const pathname = usePathname();
  return (
    <nav className="mainnav" aria-label="Main">
      {LINKS.map(({ href, text }) => {
        const current = href === "/" ? pathname === "/" : pathname === href || pathname.startsWith(`${href}/`);
        return (
          <Link key={href} href={href} aria-current={current ? "page" : undefined}>
            {text}
          </Link>
        );
      })}
    </nav>
  );
}
