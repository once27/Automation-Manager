// The words of the Sessions and Workflows pages, from the sources: no server.
import assert from "node:assert/strict";
import test from "node:test";
import {
  aboutSession,
  firstOf,
  lifetime,
  orderSessions,
  runMark,
  runsSay,
  sessionAnswer,
  sessionsSay,
  siteNames,
} from "../app/lib/browser-sessions.ts";
import { parseBrowserSession, parseWorkflowDetail } from "../app/lib/guards.ts";
import { afterFailure, leadingVersion, versionCount, whoSees, workflowAnswer, workflowsSay } from "../app/lib/workflow-words.ts";
import { browserSession, sessionRun, workflow, workflowVersion } from "./support/fake-api.mjs";

const row = (changes) => parseBrowserSession(browserSession(changes));
const at = (iso) => Date.parse(iso);

test("the bar goes from when a session was made to the end that comes first", () => {
  const made = { created_at: "2026-12-01T00:00:00Z", expires_at: "2026-12-31T00:00:00Z", idle_expires_at: "2026-12-11T00:00:00Z" };
  assert.deepEqual(lifetime(row(made), at("2026-12-06T00:00:00Z")), { share: 0.5, left: "5 days left", soon: false });
  assert.equal(lifetime(row(made), at("2026-12-10T12:00:00Z")).soon, false, "a run puts this end off");
  const last = { ...made, idle_expires_at: null };
  assert.deepEqual(lifetime(row(last), at("2026-12-28T00:00:00Z")), { share: 0.9, left: "3 days left", soon: true });
  assert.equal(lifetime(row(last), at("2026-12-29T12:00:00Z")).left, "36 hours left");
  assert.equal(lifetime(row(last), at("2026-12-30T23:00:00Z")).left, "60 minutes left");
  assert.deepEqual(lifetime(row(last), at("2027-01-01T00:00:00Z")), { share: 1, left: "Ends in a moment", soon: true }, "two clocks can differ");
  assert.equal(lifetime(row(last), at("2026-11-01T00:00:00Z")).share, 0);
  for (const changes of [{ status: "revoked" }, { status: "expired" }, { created_at: null }, { expires_at: null, idle_expires_at: null }]) {
    assert.equal(lifetime(row({ ...made, ...changes }), at("2026-12-06T00:00:00Z")), null, JSON.stringify(changes));
  }
});

test("a session that needs somebody is first, and those that ended are last", () => {
  const rows = ["revoked", "available", "expired", "needs_reset", "in_use"].map((status) => row({ status }));
  assert.deepEqual(orderSessions(rows).map(({ status }) => status), ["needs_reset", "available", "in_use", "revoked", "expired"]);
});

test("the line under the title names what has to be reset", () => {
  assert.equal(sessionsSay([row()], "1"), "1 saved login. A job can start already signed in.");
  const broken = row({ status: "needs_reset" });
  assert.equal(sessionsSay([broken, row()], "2"), "2 saved logins. portal-login has to be reset before a job can use it.");
  assert.equal(sessionsSay([broken, broken], "1000+"), "1000+ saved logins. 2 of them have to be reset before a job can use them.");
});

test("every state says whether a job can use it, and an unknown one that it is not known", () => {
  for (const status of ["available", "in_use", "needs_reset", "revoked", "expired"]) assert.doesNotMatch(sessionAnswer(status), /not known/, status);
  for (const status of ["something_new", null]) assert.match(sessionAnswer(status), /not known/);
});

test("websites lose only the usual https, and a long list says how many more there are", () => {
  assert.equal(siteNames(["https://a.example", "http://b.example:8080"]), "a.example, http://b.example:8080");
  assert.equal(firstOf(["a", "b", "c"]), "a, b, c");
  assert.equal(firstOf(["a", "b", "c", "d", "e"]), "a, b, c and 2 more");
  assert.equal(aboutSession("x", { outcome: "done", message: "Done." }).message, "About the session “x”: Done.");
});

test("a run in the strip counts as good only when the login was kept", () => {
  const marks = { saved: "kept", unchanged: "kept", run_failed: "bad", lost: "bad", refused: "lost", not_sent: "lost", superseded: "other", toString: "other" };
  for (const [outcome, mark] of Object.entries(marks)) assert.equal(runMark(sessionRun({ outcome })), mark, outcome);
  const active = sessionRun({ outcome: null, status: "active" });
  assert.equal(runMark(active), "now");
  assert.equal(runsSay([active]), null, "nothing has ended yet");
  const [good, bad] = [sessionRun(), sessionRun({ outcome: "run_failed" })];
  assert.match(runsSay([active, good]), /^After its only run/);
  assert.match(runsSay([bad]), /left no login behind/);
  assert.match(runsSay([good, good]), /^After each of the last 2 runs/);
  assert.match(runsSay([active, good, bad, good]), /^After 2 of the last 3 runs/, "the one that goes on is not counted");
});

const detail = (family, ...versions) => {
  const { versions: found, ...rest } = parseWorkflowDetail({ ...workflow(family), versions: versions.map((one, index) => workflowVersion({ id: `v${index}`, ...one })) });
  return [rest, found];
};

test("the newest version that jobs can use stands for a workflow", () => {
  const [, versions] = detail({}, { version: "1" }, { version: "2" }, { version: "3", enabled: false });
  assert.equal(leadingVersion(versions).version, "2");
  assert.equal(versionCount(versions), "3 versions, 2 enabled");
  assert.equal(leadingVersion(detail({}, { version: "1", enabled: false }, { version: "2", enabled: null })[1]).version, "2");
  assert.equal(leadingVersion([]), undefined);
});

test("whether jobs can use a workflow is never guessed", () => {
  assert.equal(workflowAnswer(...detail({}, {})), "New jobs can use it");
  assert.equal(workflowAnswer(...detail({ enabled: false }, {})), "No new job can use it");
  assert.match(workflowAnswer(...detail({}, { enabled: false })), /^No version is enabled/);
  assert.match(workflowAnswer(...detail({})), /no version/);
  for (const unknown of [detail({ enabled: null }, {}), detail({}, { enabled: null })]) assert.match(workflowAnswer(...unknown), /not known/);
  assert.deepEqual([afterFailure(null), whoSees(null), whoSees("other")], [null, null, null]);
  assert.match(afterFailure(true), /tried again by itself/);
  assert.match(afterFailure(false), /a person decides/);
});

test("the count of workflows is said only when all are on the page", () => {
  assert.match(workflowsSay([{ enabled: true }, { enabled: false }], true), /There are 2, and 1 is disabled\.$/);
  assert.doesNotMatch(workflowsSay([{ enabled: true }], false), /\d/);
});
