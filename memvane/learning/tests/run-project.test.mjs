// Project learning settings and project-side resource admission.
import { runDomain } from '../../../tests/support/runner.mjs';

runDomain({ domain: 'learning', tiers: ['project'] });
