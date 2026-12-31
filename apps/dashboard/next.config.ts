import { join } from "node:path";
import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Only the container image's build (deploy/docker/dashboard.Dockerfile) sets this: a server that runs without
  // the rest of node_modules. The files are traced from the workspace root, where pnpm keeps the packages.
  ...(process.env.DASHBOARD_STANDALONE === "1"
    ? { output: "standalone" as const, outputFileTracingRoot: join(__dirname, "../..") }
    : {}),
  // `next dev` prints every address with its query, and this one holds the provider's code. A production server
  // prints none.
  logging: { incomingRequests: { ignore: [/^\/auth\/callback/] } },
  // Lets the build-output test write to its own directory instead of .next, so
  // it cannot collide with a running `next dev`. Unset in normal use.
  distDir: process.env.DASHBOARD_DIST_DIR || ".next",
  // A custom distDir makes `next build` add its type paths to the tsconfig it
  // reads. The test points it at a throwaway file that extends the real one, so
  // the checked-in tsconfig.json is never rewritten. Unset in normal use.
  typescript: process.env.DASHBOARD_TSCONFIG ? { tsconfigPath: process.env.DASHBOARD_TSCONFIG } : {},
  // On pages and files, also when proxy.ts refuses the request. No other site may show the dashboard in a frame, and links
  // to other sites do not tell them which job was open. No browser may guess another type than the answer states. Next itself sends `Cache-Control: no-store` for pages
  // rendered per request.
  headers: async () => [
    {
      source: "/:path*",
      headers: [
        { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
        { key: "Referrer-Policy", value: "same-origin" },
        { key: "X-Content-Type-Options", value: "nosniff" },
      ],
    },
    // A job's files come from other web sites and must never run here. Later entries win over earlier ones, and
    // Next drops a header that a route sets itself if this file sets it too, so the route could not do this.
    {
      source: "/jobs/:job/files/:artifact",
      headers: [
        { key: "Content-Security-Policy", value: "default-src 'none'; sandbox; frame-ancestors 'none'" },
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "Cross-Origin-Resource-Policy", value: "same-origin" },
      ],
    },
  ],
};

export default nextConfig;
