// app/error.tsx is the backstop for a page that throws. Next renders it in the browser (the server answers a
// throw with an error shell), so this test renders the component itself: the heading, the retry button and the
// rule that the error's message is never shown.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import test from "node:test";
import { appDirectory } from "./support/dashboard.mjs";
import { h1Count } from "./support/html.mjs";

const require = createRequire(join(appDirectory, "package.json"));
const ts = require("typescript");
const { renderToStaticMarkup } = require("react-dom/server");
const { createElement } = require("react");

function load(file) {
  const source = readFileSync(join(appDirectory, file), "utf8");
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  });
  const loaded = { exports: {} };
  new Function("require", "module", "exports", outputText)(require, loaded, loaded.exports);
  return loaded.exports.default;
}

test("the error boundary has a heading and a retry button and never shows the error message", () => {
  const ErrorPage = load("app/error.tsx");
  const error = Object.assign(new Error("SECRET-ERROR-MESSAGE with /internal/path"), { digest: "abc123" });
  const html = renderToStaticMarkup(createElement(ErrorPage, { error, retry: () => {} }));
  assert.equal(h1Count(html), 1);
  assert.match(html, /<button[^>]*>Try again<\/button>/);
  assert.match(html, /Reference: <!-- -->abc123|Reference: abc123/);
  assert.equal(html.includes("SECRET-ERROR-MESSAGE"), false);
  assert.equal(html.includes("/internal/path"), false);
});

test("the error boundary copes with a thrown value that is not an Error", () => {
  const ErrorPage = load("app/error.tsx");
  for (const thrown of ["a string", null, undefined, 42, { digest: 7 }]) {
    const html = renderToStaticMarkup(createElement(ErrorPage, { error: thrown, retry: () => {} }));
    assert.equal(h1Count(html), 1);
    assert.doesNotMatch(html, /Reference:/);
  }
});
