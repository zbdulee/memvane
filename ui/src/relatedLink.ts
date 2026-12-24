/**
 * The link of a frontmatter `related` entry. The server resolves it: the screen never
 * guesses a card from the loaded list, which may be filtered or truncated.
 */
export function relatedHref(
  entry: {rel: string | null},
  toHref: (rel: string) => string | null,
): string | null {
  return entry.rel === null ? null : toHref(entry.rel);
}
