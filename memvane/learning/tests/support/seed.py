"""Class-scoped learning fixtures: what a seeded test resets in this process.

A seeded class (``tests.support.seed_case.SeedHome``) runs every test on the
same fixture paths. Two product caches are keyed by those paths and stat
stamps: the project-scope model grant and the global selector's model
identity. A test with its own HOME never met an entry of another test, so a
seeded test starts and ends with both empty.
"""
from __future__ import annotations


def forget_path_keyed_caches(case):
    from memvane.learning.context_learning import global_selector_read, project_scope
    for cache in (project_scope._MODEL_CACHE, global_selector_read._MODEL_IDENTITY_CACHE):
        cache.clear()
        case.addCleanup(cache.clear)
