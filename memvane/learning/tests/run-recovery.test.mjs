// The global Selector's recovery: blocks, open jobs, released ledgers and apply.
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['globalrecovery'] });
