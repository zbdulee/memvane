// wiki/compile source receipt and revision settlement tests (tier receipts).
import { runDomain } from '../../../../tests/support/runner.mjs';

runDomain({ domain: 'wiki/compile', tiers: ['receipts'] });
