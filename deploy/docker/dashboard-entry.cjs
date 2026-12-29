"use strict";
// Starts the dashboard in its container. Without login, everybody who reaches it reads with one shared key, so it
// starts only if the stack publishes it to this machine alone. The container cannot see how its port is
// published: compose.yaml gives it the same BROWSERFLEET_DASHBOARD_BIND that it gives the port, and no value
// counts as published to everybody.

const bind = (process.env.BROWSERFLEET_DASHBOARD_BIND ?? "").trim();
const auth = (process.env.BROWSERFLEET_DASHBOARD_AUTH ?? "").trim();
const thisMachine = /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(bind) || bind === "::1" || bind === "[::1]";

if (auth !== "oidc" && !thisMachine) {
  console.error(
    "Dashboard not started: BROWSERFLEET_DASHBOARD_BIND is not a loopback address (127.x.x.x or [::1]) and " +
      "BROWSERFLEET_DASHBOARD_AUTH is not oidc. Without login everybody who reaches the dashboard reads with one " +
      "shared key. Set BROWSERFLEET_DASHBOARD_BIND=127.0.0.1, or turn login on.",
  );
  process.exit(1);
}

require("./apps/dashboard/server.js");
