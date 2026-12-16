// The wiki/compile domain's Python tests, one node test per tier (tests/support/runner.mjs).
// The source receipt modules (run-receipts) and the state-table cell modules (run-cells) have their
// own focused runners, so each runner stays inside one focused budget on system Python 3.9.
import { runDomain } from '../../../../tests/support/runner.mjs';

runDomain({ domain: 'wiki/compile' });
