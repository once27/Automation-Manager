// The stylesheet and theme rules, checked from the sources (no Next.js server): colour contrast in both themes,
// one place for colour values, no remote resources, the client-component allow-list and the theme choice.
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import test from "node:test";
import vm from "node:vm";
import { THEME_SCRIPT, isTheme, nextTheme } from "../app/lib/theme.ts";
import { appDirectory } from "./support/dashboard.mjs";

const appRoot = join(appDirectory, "app");
const stripComments = (text) => text.replace(/\/\*[\s\S]*?\*\//g, "");
// globals.css holds the tokens; the rules of the pages are in styles/, which only globals.css imports.
const STYLES = ["frame", "overview", "jobs", "workers", "settings"];
const css = stripComments(readFileSync(join(appRoot, "globals.css"), "utf8"));
const rules = STYLES.map((name) => stripComments(readFileSync(join(appRoot, `styles/${name}.css`), "utf8"))).join("\n");

/** The body of the first rule whose selector (or at-rule prelude) is exactly `selector`. */
function block(text, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(`(^|[};{])\\s*${escaped}\\s*\\{`).exec(text);
  assert(match, `no rule for ${selector}`);
  const start = match.index + match[0].length;
  let depth = 1;
  let index = start;
  for (; index < text.length && depth > 0; index += 1) {
    if (text[index] === "{") depth += 1;
    if (text[index] === "}") depth -= 1;
  }
  return text.slice(start, index - 1);
}

const declarations = (body) =>
  Object.fromEntries(
    body
      .split(";")
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => [line.slice(0, line.indexOf(":")).trim(), line.slice(line.indexOf(":") + 1).trim()]),
  );

const LIGHT = ":root";
const DARK_SYSTEM = ':root:not([data-theme="light"])';
const DARK_CHOSEN = ':root[data-theme="dark"]';

const light = declarations(block(css, LIGHT));
const darkBySystem = declarations(block(block(css, "@media (prefers-color-scheme: dark)"), DARK_SYSTEM));
const darkByButton = declarations(block(css, DARK_CHOSEN));

function channels(hex) {
  const match = /^#([0-9a-f]{6})$/i.exec(hex ?? "");
  assert(match, `not a 6 digit hex colour: ${hex}`);
  return [0, 2, 4].map((at) => parseInt(match[1].slice(at, at + 2), 16));
}

const linear = (value) => {
  const c = value / 255;
  return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
};
const luminance = ([r, g, b]) => 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
function contrast(a, b) {
  const [high, low] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (high + 0.05) / (low + 0.05);
}
const colour = (tokens, name) => channels(tokens[`--${name}`]);
test("the two dark blocks are identical and define the same tokens as the light one", () => {
  assert.deepEqual(darkByButton, darkBySystem);
  assert.deepEqual(Object.keys(darkByButton).sort(), Object.keys(light).sort());
  assert.equal(light["color-scheme"], "light");
  assert.equal(darkByButton["color-scheme"], "dark");
});

const TEXT = [
  ...["bg", "card", "soft", "floor", "selected"].flatMap((on) => [["fg", on], ["muted", on]]),
  ...["bg", "card", "floor", "selected"].map((on) => ["accent", on]),
  ...["ok", "info", "warn", "bad"].flatMap((tone) => [[tone, `${tone}-bg`], [tone, "card"], [tone, "bg"], [tone, "floor"]]),
  ["fg", "bad-bg"],
  ["muted", "bad-bg"],
  ["fg", "ok-bg"],
  ["muted", "ok-bg"],
  ["fg", "warn-bg"],
  ["muted", "warn-bg"],
  ["on-accent", "accent"],
  ["on-ink", "ink"],
  ["done-fg", "done"],
  ["on-danger", "danger"],
  ["on-late", "late"],
  ...[1, 2, 3, 4, 5, 6].map((tile) => ["on-tile", `tile-${tile}`]),
];
// Graphics that carry meaning: borders of controls, slot fills, chart marks.
const GRAPHICS = [
  ["control", "bg"],
  ["control", "card"],
  ["accent", "soft"],
  ["danger", "bg"],
  ["danger", "card"],
  ["bad", "soft"],
  // The edge of the blocks and bars whose own fill is too pale beside the page.
  ...["bg", "floor", "card", "soft", "selected"].flatMap((on) => [["done-edge", on], ["late-edge", on]]),
  ["late-edge", "warn-bg"],
];

for (const [theme, tokens] of [["light", light], ["dark", darkByButton]]) {
  test(`${theme}: text has at least 4.5:1 and large text and graphics at least 3:1`, () => {
    for (const [minimum, pairs] of [[4.5, TEXT], [3, GRAPHICS]]) {
      for (const [ink, ground] of pairs) {
        const ratio = contrast(colour(tokens, ink), colour(tokens, ground));
        assert(ratio >= minimum, `${theme} ${ink} on ${ground} is ${ratio.toFixed(2)}, needs ${minimum}`);
      }
    }
  });
}

test("each part of the bar of finished jobs has a fill or an edge of at least 3:1 on the card", () => {
  const drawnBy = { "bar-ok": ["background", "ok"], "bar-bad": ["background", "bad"], "bar-late": ["border", "warn"] };
  for (const [name, [property, token]] of Object.entries(drawnBy)) {
    assert.match(declarations(block(rules, `.${name}`))[property], new RegExp(`var\\(--${token}\\)$`), name);
    for (const tokens of [light, darkByButton]) assert(contrast(colour(tokens, token), colour(tokens, "card")) >= 3, name);
  }
});

test("a pale fill of the jobs and sessions pages always has its edge", () => {
  for (const name of ["jobs", "settings"]) {
    const text = stripComments(readFileSync(join(appRoot, `styles/${name}.css`), "utf8"));
    const filled = [...text.matchAll(/([^{}]+)\{([^{}]*background: var\(--(done|late)\)[^{}]*)\}/g)];
    assert(filled.length > 0, name);
    for (const [, selector, body, fill] of filled) assert(body.includes(`var(--${fill}-edge)`), `${name}: ${selector.trim()}`);
  }
});

function sourceFiles(directory) {
  return readdirSync(directory).flatMap((entry) => {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) return sourceFiles(path);
    return /\.(ts|tsx|css)$/.test(entry) ? [path] : [];
  });
}

const COLOUR_LITERAL = /#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color-mix)\(|\[#/i;

test("colour values are written only in the token blocks", () => {
  let outside = css;
  for (const body of [block(css, LIGHT), block(css, DARK_CHOSEN), block(css, "@media (prefers-color-scheme: dark)")]) {
    assert(outside.includes(body));
    outside = outside.replace(body, "");
  }
  assert.doesNotMatch(outside.replace(/unicode-range:[^;]*;/g, ""), COLOUR_LITERAL, "globals.css");
  assert.doesNotMatch(rules, COLOUR_LITERAL, "styles");
  for (const file of sourceFiles(appRoot).filter((path) => !path.endsWith(".css"))) {
    assert.doesNotMatch(stripComments(readFileSync(file, "utf8")), COLOUR_LITERAL, relative(appRoot, file));
  }
});

test("the stylesheets import only Tailwind and each other, have no default palette and load only the bundled font", () => {
  assert.deepEqual(css.match(/@import[^;]*;/g), [
    '@import "tailwindcss" source(".");',
    ...STYLES.map((name) => `@import "./styles/${name}.css";`),
  ]);
  const fonts = ["latin-ext", "latin"].map((set) => `fonts/mona-sans-${set}-wdth-normal.woff2`);
  assert.deepEqual(css.match(/url\([^)]*\)/g), fonts.map((font) => `url("./${font}")`));
  for (const file of [...fonts, "fonts/OFL.txt"]) assert(statSync(join(appRoot, file)).size > 0, file);
  assert.doesNotMatch(rules, /@import|url\(|@font-face/i);
  assert.match(css, /--color-\*:\s*initial/);
  assert.deepEqual(
    sourceFiles(appRoot).filter((path) => path.endsWith(".css")).sort(),
    [join(appRoot, "globals.css"), ...STYLES.map((name) => join(appRoot, `styles/${name}.css`))].sort(),
  );
  for (const file of sourceFiles(appRoot)) {
    assert.doesNotMatch(readFileSync(file, "utf8"), /next\/font|https:\/\/fonts\./, relative(appRoot, file));
  }
});

test("only the nine known files are client components, and the two display ones take no props", () => {
  const clients = sourceFiles(appRoot)
    .filter((file) => /^\s*["']use client["']/m.test(readFileSync(file, "utf8")))
    .map((file) => relative(appRoot, file).replaceAll("\\", "/"))
    .sort();
  assert.deepEqual(clients, [
    "components/actions.tsx",
    "components/key-answers.tsx",
    "components/key-form.tsx",
    "components/main-nav.tsx",
    "components/pool-form.tsx",
    "components/theme-toggle.tsx",
    "components/worker-move.tsx",
    "error.tsx",
    "refresh.tsx",
  ]);
  assert.match(readFileSync(join(appRoot, "components/main-nav.tsx"), "utf8"), /export function MainNav\(\)/);
  assert.match(readFileSync(join(appRoot, "components/theme-toggle.tsx"), "utf8"), /export function ThemeToggle\(\)/);
  const layout = readFileSync(join(appRoot, "layout.tsx"), "utf8");
  assert.match(layout, /<MainNav \/>/);
  assert.match(layout, /<ThemeToggle \/>/);
});

test("the button switches away from whichever theme is in effect", () => {
  assert.equal(nextTheme(undefined, false), "dark");
  assert.equal(nextTheme(undefined, true), "light");
  assert.equal(nextTheme("light", true), "dark", "a choice beats the system");
  assert.equal(nextTheme("dark", false), "light");
  assert.equal(nextTheme("junk", true), "light", "junk counts as no choice");
  assert.deepEqual(["light", "dark", "Dark", "", null, 1].map(isTheme), [true, true, false, false, false, false]);
});

/** Runs the inline head script against a fake storage and returns the data-theme it set, or undefined. */
function runThemeScript(getItem) {
  let applied;
  vm.runInNewContext(THEME_SCRIPT, {
    localStorage: { getItem },
    document: { documentElement: { setAttribute: (name, value) => name === "data-theme" && (applied = value) } },
  });
  return applied;
}

test("the head script applies only a stored light or dark, and survives blocked storage", () => {
  assert.equal(runThemeScript(() => "dark"), "dark");
  assert.equal(runThemeScript(() => "light"), "light");
  for (const junk of [null, "", "solarized", '"><img src=x>']) assert.equal(runThemeScript(() => junk), undefined);
  assert.equal(
    runThemeScript(() => {
      throw new Error("blocked");
    }),
    undefined,
  );
});

test("every page begins with a link to its main content, which shows when the keyboard reaches it", () => {
  const layout = readFileSync(join(appRoot, "layout.tsx"), "utf8");
  assert.match(layout, /<body>\s*<a className="skip" href="#content">\s*Skip to main content\s*<\/a>/);
  assert.match(layout, /<main id="content" tabIndex=\{-1\}>/);
  const frame = readFileSync(join(appRoot, "styles/frame.css"), "utf8");
  assert.match(frame, /\.skip:not\(:focus\)/);
});
