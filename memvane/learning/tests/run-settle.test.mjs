// Global Selector pass ends, wake holds, and periodic checks beside an unsettled renewal.
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['globalsettle'] });
