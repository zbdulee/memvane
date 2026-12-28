"""Public wiki compile operations."""
from __future__ import annotations


def run(project):
    from memvane.wiki.compile.selected_execution import run as implementation
    return implementation(project)


def local_duplicate_pairs(root, wiki, bound, deadline, accept, enqueue):
    from memvane.wiki.compile.wiki_compile_retrieval import local_duplicate_pairs as implementation
    return implementation(root, wiki, bound, deadline, accept, enqueue)
