// Frontmatter `related` links (ui/src/relatedLink.ts): only the server's rel opens a card.
import assert from 'node:assert/strict';
import test from 'node:test';

import { relatedHref } from '../../../ui/src/relatedLink.ts';

const toHref = rel => `#card=${rel}`;

test('a resolved entry links its card, also one outside the loaded list', () => {
  assert.equal(relatedHref({ name: 'alpha key', rel: 'concepts/a.md' }, toHref), '#card=concepts/a.md');
});

test('an unresolved entry has no link, whatever its name looks like', () => {
  assert.equal(relatedHref({ name: 'concepts/a.md', rel: null }, toHref), null);
});
