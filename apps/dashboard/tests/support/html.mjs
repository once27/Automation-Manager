/** The markup the dashboard uses for a missing value: a hidden dash plus visually hidden "not available". */
export const PLACEHOLDER_HTML = '<span aria-hidden="true">—</span><span class="visually-hidden">not available</span>';

/** Collapses the placeholder markup to a plain dash and drops React's text-node separators, so text assertions stay about the displayed value. */
export function plainPlaceholders(html) {
  return html.split(PLACEHOLDER_HTML).join("—").replaceAll("<!-- -->", "");
}

/** Text of the first element carrying data-testid="<id>" (single text child only). */
export function testid(html, id) {
  const match = new RegExp(`data-testid="${id}"[^>]*>([^<]*)<`).exec(plainPlaceholders(html));
  return match ? match[1] : undefined;
}

/** Text of every element carrying data-testid="<id>" (single text child only), in document order. */
export function testids(html, id) {
  return [...plainPlaceholders(html).matchAll(new RegExp(`data-testid="${id}"[^>]*>([^<]*)<`, "g"))].map((match) => match[1]);
}

/** The text of the document <title>, or undefined. */
export function titleOf(html) {
  const match = /<title[^>]*>([^<]*)<\/title>/.exec(html);
  return match ? match[1] : undefined;
}

/** How many <h1> elements the page has. */
export function h1Count(html) {
  return (html.match(/<h1[\s>]/g) ?? []).length;
}

/** The page's text with tags removed and entities left as they are; for "this string never appears" checks. */
export function visibleText(html) {
  return plainPlaceholders(html)
    .replace(/<script[\s\S]*?<\/script>/g, " ")
    .replace(/<style[\s\S]*?<\/style>/g, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ");
}
