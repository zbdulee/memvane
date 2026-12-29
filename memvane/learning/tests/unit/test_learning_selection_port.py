"""Checks for the published selection port and recall coordinator."""
import ast
import unittest
from pathlib import Path

from memvane.learning.context_learning import selection_port as P


class SelectionPortTests(unittest.TestCase):
    def test_port_imports_nothing_that_writes(self):
        source = Path('memvane/learning/context_learning/selection_port.py').read_text(encoding='utf8')
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or '')
        # Published-row validation adds only pure hashing and syntax checks.
        self.assertEqual(imported, {'__future__', 'hashlib', 're'})
        # Code after the module docstring (which names the excluded writers).
        body = source.split('"""', 2)[-1]
        for token in ('open(', 'write', 'mkdir', 'unlink', 'replace(', 'rename', 'subprocess'):
            self.assertNotIn(token, body, token)

# ── selection_read: the coordinator recall calls for live selection ─────────
class SelectionReadDeadlineTests(unittest.TestCase):
    """Without a caller deadline, the selector gets ``queryTimeout`` clamped to 0.2–30 s."""

    NOW = 1000.0

    def deadline_for(self, config, **given):
        from unittest.mock import patch
        import time
        from memvane.learning.context_learning import live_select, seam
        from memvane.learning.context_learning import selection_read as R
        rows = [{'id': 'wiki/a.md', 'revision_sha256': 'a' * 64}]
        seen = []

        def choose(state, prompt, rows, *, deadline, **kwargs):
            seen.append(deadline)
            return None, 'synthetic_no_selection', {}

        with patch.object(P, 'published_candidate_rows', return_value=rows), \
                patch.object(seam, '_private_state', return_value=Path('/synthetic/state')), \
                patch.object(live_select, 'choose', side_effect=choose), \
                patch.object(time, 'monotonic', return_value=self.NOW):
            out = R.select_published([{'generation': 1}], prompt='synthetic', config=config,
                                     project_root='/synthetic/project', wiki_names=['wiki'],
                                     scope_id='scope', **given)
        self.assertEqual(out['reason'], 'synthetic_no_selection')
        self.assertEqual(len(seen), 1)
        return seen[0] - self.NOW

    def test_query_timeout_is_clamped_to_the_selection_window(self):
        for timeout, budget in ((100, 30.0), (30, 30.0), (7, 7.0), (0.2, 0.2), (0.01, 0.2), (0, 0.2)):
            with self.subTest(queryTimeout=timeout):
                self.assertAlmostEqual(self.deadline_for({'queryTimeout': timeout}), budget, places=9)

    def test_missing_query_timeout_uses_the_five_second_default(self):
        self.assertAlmostEqual(self.deadline_for({}), 5.0, places=9)

    def test_caller_deadline_is_used_as_given(self):
        self.assertAlmostEqual(self.deadline_for({'queryTimeout': 100}, deadline=self.NOW + 45), 45.0,
                               places=9)

    def test_global_fallback_counts_both_calls_and_keeps_the_first_phase_on_empty_timeout(self):
        from unittest.mock import Mock, patch
        from memvane.learning.context_learning import candidate_apply, selection_read
        from memvane.learning.context_learning.global_selector_rules import GLOBAL_POINTER_TOKEN

        first = {'client_phase': 'receive', 'client_deadline_left_ms': -3,
                 'service_budget_ms': 1400, 'deadline_origin': 'policy_timeout'}
        choose = Mock(side_effect=[(None, 'resident_service_deadline_expired', first),
                                   (None, 'timeout', {})])
        with patch.object(candidate_apply, 'readable') as readable:
            ids, reason, resources = selection_read._choose_with_fallback(
                choose, Path('/synthetic/state'), 'Synthetic', [], fingerprint='f' * 64,
                deadline=10, pointer=GLOBAL_POINTER_TOKEN, ensure_service=None,
                skip_busy=False, pair_budget=None, lane=None, allow_admit_spawn=True)
        self.assertEqual((ids, reason, resources), (None, 'timeout', {**first, 'selector_attempts': 2}))
        self.assertEqual([call.kwargs['pointer_name'] for call in choose.call_args_list],
                         [GLOBAL_POINTER_TOKEN, 'active-checkpoint.json'])
        readable.assert_called_once()


if __name__ == '__main__':
    unittest.main(verbosity=2)
