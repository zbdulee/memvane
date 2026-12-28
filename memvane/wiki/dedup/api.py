"""Public wiki deduplication operations."""
from __future__ import annotations

from memvane.wiki.dedup.types import OUTCOME_OK, OUTCOME_UNAVAILABLE


def max_pairs_per_compile(compile_cfg):
    from memvane.wiki.dedup.wiki_dedup_judge import max_pairs_per_compile as implementation
    return implementation(compile_cfg)


def is_available(compile_cfg, engine=''):
    from memvane.wiki.dedup.wiki_dedup_judge import is_available as implementation
    return implementation(compile_cfg, engine)


def read_card(path):
    from memvane.wiki.dedup.wiki_dedup_judge import read_card as implementation
    return implementation(path)


def judge_pair(root, compile_cfg, page_a, page_b, engine=''):
    from memvane.wiki.dedup.wiki_dedup_judge import judge_pair as implementation
    return implementation(root, compile_cfg, page_a, page_b, engine)


def diagnostics(info):
    from memvane.wiki.dedup.wiki_dedup_judge import diagnostics as implementation
    return implementation(info)


def run(cwd):
    from memvane.wiki.dedup.wiki_dedup_scan import run as implementation
    return implementation(cwd)


def log(message):
    from memvane.wiki.dedup.wiki_dedup_scan import log as implementation
    return implementation(message)


def review(cwd, *, deadline, local_pairs, revisit=None):
    from memvane.wiki.dedup.wiki_dedup_review import run as implementation
    return implementation(cwd, deadline=deadline, local_pairs=local_pairs, revisit=revisit)


def recover_published_merges(cwd):
    from memvane.wiki.dedup.wiki_dedup_review import recover_published_merges as implementation
    return implementation(cwd)
