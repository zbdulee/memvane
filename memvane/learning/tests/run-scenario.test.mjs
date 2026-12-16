// Learning state machines and end-to-end scenarios (lp1, lp2, the shipped scripts).
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['statemachine', 'scenario'] });
