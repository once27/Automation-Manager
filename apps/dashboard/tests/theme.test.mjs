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
const css = stripComments(readFileSync(join(appRoot, "globals.css"), "utf8"));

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
  const match = /^#([0-9a-f]{6})([0-9a-f]{2})?$/i.exec(hex ?? "");
  assert(match, `not a 6 or 8 digit hex colour: ${hex}`);
  const rgb = [0, 2, 4].map((at) => parseInt(match[1].slice(at, at + 2), 16));
  return { rgb, alpha: match[2] ? parseInt(match[2], 16) / 255 : 1 };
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
const colour = (tokens, name) => channels(tokens[`--${name}`]).rgb;
/** A translucent token painted over an opaque one. */
function over(tokens, top, bottom) {
  const { rgb, alpha } = channels(tokens[`--${top}`]);
  return rgb.map((value, index) => value * alpha + colour(tokens, bottom)[index] * (1 - alpha));
}

test("the two dark blocks are identical and define the same tokens as the light one", () => {
  assert.deepEqual(darkByButton, darkBySystem);
  assert.deepEqual(Object.keys(darkByButton).sort(), Object.keys(light).sort());
  assert.equal(light["color-scheme"], "light");
  assert.equal(darkByButton["color-scheme"], "dark");
});

const TEXT = [
  ...["bg", "card", "soft"].flatMap((on) => [["fg", on], ["muted", on]]),
  ["accent", "bg"],
  ["accent", "card"],
  ["ok", "ok-bg"],
  ["info", "info-bg"],
  ["warn", "warn-bg"],
  ["bad", "bad-bg"],
  ...["ok", "info", "warn", "bad"].map((tone) => [tone, "card"]),
  ["fg", "bad-bg"],
  ["muted", "bad-bg"],
  ["fg", "ok-bg"],
  ["muted", "ok-bg"],
  ["on-accent", "accent"],
  ["on-accent", "bad"],
];
// Large heading text and graphics that carry meaning: borders of controls, slot fills, chart marks.
const GRAPHICS = [
  ["accent-2", "bg"],
  ["control", "bg"],
  ["control", "card"],
  ["accent", "soft"],
  ["accent-2", "card"],
  ["bad", "soft"],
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

  test(`${theme}: text stays readable over the strongest point of the page glows`, () => {
    for (const glow of ["glow-a", "glow-b"]) {
      const ground = over(tokens, glow, "bg");
      for (const ink of ["fg", "muted"]) {
        const ratio = contrast(colour(tokens, ink), ground);
        assert(ratio >= 4.5, `${theme} ${ink} on ${glow} is ${ratio.toFixed(2)}`);
      }
    }
  });
}

// The darkest point text can sit on: a glow at full strength with a horizontal and a vertical grid line under it.
test("light: muted text stays readable where the grid lines cross under a glow", () => {
  const [line, ...rest] = [channels(light["--grid"]), colour(light, "bg")];
  const cross = [1, 2].reduce((ground) => line.rgb.map((v, i) => v * line.alpha + ground[i] * (1 - line.alpha)), rest[0]);
  for (const glow of ["glow-a", "glow-b"]) {
    const { rgb, alpha } = channels(light[`--${glow}`]);
    const ground = rgb.map((v, i) => v * alpha + cross[i] * (1 - alpha));
    const ratio = contrast(colour(light, "muted"), ground);
    assert(ratio >= 4.5, `muted over ${glow} and grid is ${ratio.toFixed(2)}`);
  }
});

test("each part of the bar of finished jobs has a fill or an edge of at least 3:1 on the card", () => {
  const drawnBy = { "bar-ok": ["background", "ok"], "bar-bad": ["background", "bad"], "bar-late": ["border", "warn"] };
  for (const [name, [property, token]] of Object.entries(drawnBy)) {
    assert.match(declarations(block(css, `.${name}`))[property], new RegExp(`var\\(--${token}\\)$`), name);
    for (const tokens of [light, darkByButton]) assert(contrast(colour(tokens, token), colour(tokens, "card")) >= 3, name);
  }
});

// Over the stacked glows and grid lines the breadcrumb measured under 4.5:1 in Chromium (light theme), so it
// sits on the plain page colour, where the pairs checked above apply.
test("the breadcrumbs are backed by the plain page colour", () => {
  assert.equal(declarations(block(css, ".crumbs")).background, "var(--bg)");
  for (const page of ["jobs/[id]/page.tsx", "workers/[id]/page.tsx", "pools/[id]/page.tsx", "sessions/[id]/page.tsx", "settings/keys/page.tsx"]) {
    assert.match(readFileSync(join(appRoot, page), "utf8"), /<p className="eyebrow crumbs">\s*<Link/, page);
  }
});

test("the ratios are the ones the plan recorded from the approved mockup", () => {
  const both = (ink, ground) =>
    [light, darkByButton].map((tokens) => contrast(colour(tokens, ink), colour(tokens, ground)).toFixed(2));
  assert.deepEqual(both("fg", "bg"), ["17.66", "17.48"]);
  assert.deepEqual(both("muted", "card"), ["7.15", "7.14"]);
  assert.deepEqual(both("accent", "card"), ["5.39", "6.96"]);
  assert.deepEqual(both("ok", "ok-bg"), ["4.76", "8.75"]);
  assert.deepEqual(both("warn", "warn-bg"), ["4.94", "8.68"]);
  assert.deepEqual(both("on-accent", "bad"), ["6.53", "8.26"]);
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
  assert.doesNotMatch(outside, COLOUR_LITERAL, "globals.css");
  for (const file of sourceFiles(appRoot).filter((path) => !path.endsWith(".css"))) {
    assert.doesNotMatch(stripComments(readFileSync(file, "utf8")), COLOUR_LITERAL, relative(appRoot, file));
  }
});

test("the stylesheet imports only Tailwind, has no default palette and loads nothing", () => {
  assert.deepEqual(css.match(/@import[^;]*;/g), ['@import "tailwindcss" source(".");']);
  assert.doesNotMatch(css, /url\(|@font-face/i);
  assert.match(css, /--color-\*:\s*initial/);
  assert.deepEqual(sourceFiles(appRoot).filter((path) => path.endsWith(".css")), [join(appRoot, "globals.css")]);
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
