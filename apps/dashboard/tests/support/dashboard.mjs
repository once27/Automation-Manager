import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:net";
import { once } from "node:events";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join, resolve } from "node:path";

export const appDirectory = resolve(dirname(fileURLToPath(import.meta.url)), "../..");

// `next dev` in the tests writes to its own directory, so it never collides with a developer's running
// `pnpm dev` (which holds a lock in .next). A custom distDir makes Next add its type paths to the tsconfig it
// reads, so a throwaway file that extends the real one is read instead and tsconfig.json stays untouched.
// Both are git-ignored. The build test uses its own pair (see build.test.mjs).
const TEST_DIST_DIR = ".next-test";
const TEST_TSCONFIG = "tsconfig.test.json";
const OUTPUT_LINES = 200;

async function availablePort() {
  const probe = createServer();
  probe.listen(0, "127.0.0.1");
  await once(probe, "listening");
  const address = probe.address();
  assert(address && typeof address !== "string");
  const { port } = address;
  await new Promise((resolveClose, rejectClose) =>
    probe.close((error) => (error ? rejectClose(error) : resolveClose())),
  );
  return port;
}

/**
 * Start `next dev` (or `next start`) with an explicit environment. The shell's own BROWSERFLEET_DASHBOARD_*
 * variables are removed first so that a test never depends on the developer's machine. The server's output is
 * kept (last 200 lines) and attached to every failure message. `env` may be a function of the server's address,
 * which login needs in its settings.
 */
export async function startDashboard(env = {}, { command = "dev" } = {}) {
  const port = await availablePort();
  const nextCli = resolve(appDirectory, "node_modules/next/dist/bin/next");
  const childEnv = { ...process.env };
  for (const name of Object.keys(childEnv)) {
    if (name.startsWith("BROWSERFLEET_DASHBOARD_")) delete childEnv[name];
  }
  const tsconfigPath = join(appDirectory, "tsconfig.json");
  const tsconfigBefore = readFileSync(tsconfigPath);
  if (command === "dev") {
    const testTsconfig = join(appDirectory, TEST_TSCONFIG);
    if (!existsSync(testTsconfig)) writeFileSync(testTsconfig, '{ "extends": "./tsconfig.json" }\n');
    childEnv.DASHBOARD_DIST_DIR = TEST_DIST_DIR;
    childEnv.DASHBOARD_TSCONFIG = TEST_TSCONFIG;
  }
  const base = `http://127.0.0.1:${port}`;
  Object.assign(childEnv, typeof env === "function" ? env(base) : env);

  const server = spawn(
    process.execPath,
    [nextCli, command, "--hostname", "127.0.0.1", "--port", String(port)],
    { cwd: appDirectory, stdio: ["ignore", "pipe", "pipe"], env: childEnv },
  );
  // Both streams must be drained, or a full pipe stalls the server.
  let lines = [];
  let partial = "";
  const keep = (chunk) => {
    const parts = (partial + chunk).split(/\r?\n/);
    partial = parts.pop() ?? "";
    lines = [...lines, ...parts].slice(-OUTPUT_LINES);
  };
  server.stdout.on("data", keep);
  server.stderr.on("data", keep);
  const output = () => [...lines, partial].filter(Boolean).join("\n");

  async function get(path, { rsc = false } = {}) {
    const deadline = Date.now() + 55_000;
    let lastError;
    while (Date.now() < deadline) {
      if (server.exitCode !== null) {
        throw new Error(`Next.js (${command}) exited with code ${server.exitCode}. Output:\n${output()}`);
      }
      try {
        const response = await fetch(`${base}${path}`, {
          headers: rsc ? { RSC: "1" } : {},
          signal: AbortSignal.timeout(Math.max(deadline - Date.now(), 1)),
        });
        return { status: response.status, body: await response.text() };
      } catch (error) {
        lastError = error;
        await new Promise((resolveDelay) => setTimeout(resolveDelay, 250));
      }
    }
    throw new Error(`Next.js (${command}) did not answer ${path} in time: ${lastError}. Output:\n${output()}`);
  }

  async function stop() {
    if (server.exitCode === null) {
      server.kill();
      await Promise.race([once(server, "exit"), new Promise((r) => setTimeout(r, 2_000))]);
    }
    assert(
      readFileSync(tsconfigPath).equals(tsconfigBefore),
      "the dashboard server must not rewrite the checked-in tsconfig.json",
    );
  }

  return { base, get, stop, output };
}
