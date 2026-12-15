import type { Metadata } from "next";
import Link from "next/link";

// Not a child of the layout's title template, so the full title is given.
export const metadata: Metadata = { title: { absolute: "Not found | BrowserFleet" } };

export default function NotFound() {
  return (
    <>
      <h1>Not found</h1>
      <p>
        This page does not exist, or the job or worker is not visible to the dashboard key.{" "}
        <Link href="/">Back to the overview</Link>
      </p>
    </>
  );
}
