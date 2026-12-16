// wiki/compile state-table cell tests: one test per persisted-state cell (tier cells).
import { runDomain } from '../../../../tests/support/runner.mjs';

runDomain({ domain: 'wiki/compile', tiers: ['cells'] });
