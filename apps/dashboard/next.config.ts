import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Lets the build-output test write to its own directory instead of .next, so
  // it cannot collide with a running `next dev`. Unset in normal use.
  distDir: process.env.DASHBOARD_DIST_DIR || ".next",
  // A custom distDir makes `next build` add its type paths to the tsconfig it
  // reads. The test points it at a throwaway file that extends the real one, so
  // the checked-in tsconfig.json is never rewritten. Unset in normal use.
  typescript: process.env.DASHBOARD_TSCONFIG ? { tsconfigPath: process.env.DASHBOARD_TSCONFIG } : {},
};

export default nextConfig;
