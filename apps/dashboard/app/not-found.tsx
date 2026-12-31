import type { Metadata } from "next";
import Link from "next/link";
import { Card } from "./components/ui/card";

// Not a child of the layout's title template, so the full title is given.
export const metadata: Metadata = { title: { absolute: "Not found | BrowserFleet" } };

export default function NotFound() {
  return (
    <div className="page">
      <h1 className="mt-6">Not found</h1>
      <Card className="mt-4 max-w-2xl">
        <p>
          This page does not exist, or the job, worker or workflow is not visible here.{" "}
          <Link href="/">Back to the overview</Link>
        </p>
      </Card>
    </div>
  );
}
