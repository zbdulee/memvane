"""Learning's lease and file helpers are the shared kernel/runtime primitives, not copies.

Checks where each helper is defined, without importing a runtime internal
(runtime keeps its own alias identity checks).
"""
import unittest

class Aliases(unittest.TestCase):
    def test_learning_uses_kernel_primitives(self):
        from memvane.kernel import atomic_rename
        from memvane.learning.context_learning import learning_profile, learning_queue, local_cycle, resident, training_cursor
        self.assertFalse(hasattr(resident, '_private_state'))
        self.assertFalse(hasattr(resident, '_private_lock'))
        for module in (learning_profile, learning_queue, training_cursor):
            self.assertIs(module.private_state, atomic_rename.private_state)
        self.assertIs(learning_queue.private_lock, atomic_rename.private_lock)
        self.assertIs(local_cycle._atomic_json, atomic_rename.atomic_json)
        self.assertEqual(local_cycle.MAX_FILE, 16 * 1024 * 1024)


if __name__ == '__main__':
    unittest.main()
