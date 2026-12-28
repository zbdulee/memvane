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


def review(cwd, *, deadline, local_pairs, revisit=None, more=False):
    from memvane.wiki.dedup.wiki_dedup_review import run as implementation
    return implementation(cwd, deadline=deadline, local_pairs=local_pairs, revisit=revisit, more=more)


def recover_published_merges(cwd):
    from memvane.wiki.dedup.wiki_dedup_review import recover_published_merges as implementation
    return implementation(cwd)


def opened_directory(path):
    from memvane.wiki.dedup.sweep_state import opened_directory as implementation
    return implementation(path)


def check_overlay(fd):
    from memvane.wiki.dedup.sweep_state import check_overlay as implementation
    return implementation(fd)


def init_overlay_state(db):
    from memvane.wiki.dedup.sweep_state import init_overlay_state as implementation
    return implementation(db)


def reset_overlay_state(db, identity):
    from memvane.wiki.dedup.sweep_state import reset_overlay_state as implementation
    return implementation(db, identity)


def overlay_value(db, key):
    from memvane.wiki.dedup.sweep_state import overlay_value as implementation
    return implementation(db, key)


def set_overlay_value(db, key, value):
    from memvane.wiki.dedup.sweep_state import set_overlay_value as implementation
    return implementation(db, key, value)


def sweep_pending(root):
    from memvane.wiki.dedup.sweep_state import sweep_pending as implementation
    return implementation(root)


def runnable_sweep(root):
    from memvane.wiki.dedup.wiki_dedup_review import runnable_sweep as implementation
    return implementation(root)
