// A workflow's mark: its first letter on a colour. No imports, so tests can load this file directly.

const COLOURS = 6;

/** One of the six colours of `styles/frame.css`, always the same for the same name. */
export function tileColour(name: string): number {
  let sum = 0;
  for (const character of name) sum = (sum * 31 + (character.codePointAt(0) ?? 0)) >>> 0;
  return (sum % COLOURS) + 1;
}

/** The first letter or digit of a name, or a question mark. */
export function tileLetter(name: string): string {
  return /[\p{L}\p{N}]/u.exec(name)?.[0].toUpperCase() ?? "?";
}
