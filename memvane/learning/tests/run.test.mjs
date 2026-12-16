// The learning domain's general Python tests (tests/support/runner.mjs). Scenarios and state
// machines, project settings and admission, and the global Selector's wake and recovery
// tables each have their own runner so that one runner stays within its time budget.
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['unit', 'integration'] });
