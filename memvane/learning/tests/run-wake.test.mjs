// The global Selector's wake: its due, ledger, backoff, enumeration and project handoff.
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['globalwake'] });
