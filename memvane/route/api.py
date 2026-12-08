"""Public route-record and collection-root operations."""
from __future__ import annotations

from memvane.route.types import SETTINGS_IDENTITY_SCHEMA


def classify_v4(root, settings, record, *, inspect_store=True):
    from memvane.route.index_host_route import _classify_v4 as implementation
    return implementation(root, settings, record, inspect_store=inspect_store)


def derived_collections(record, root, settings_bytes):
    from memvane.route.index_host_route import _derived_collections as implementation
    return implementation(record, root, settings_bytes)


def multi_compile_supported(raw, cfg, root, wiki_root):
    from memvane.route.index_host_route import _multi_compile_supported as implementation
    return implementation(raw, cfg, root, wiki_root)


def multi_settings_supported(raw, cfg, names):
    from memvane.route.index_host_route import _multi_settings_supported as implementation
    return implementation(raw, cfg, names)


def pairs(items):
    from memvane.route.index_host_route import _pairs as implementation
    return implementation(items)


def read_regular(path, limit, *, dir_fd=None):
    from memvane.route.index_host_route import _read_regular as implementation
    return implementation(path, limit, dir_fd=dir_fd)


def source_for_collection(root, relative):
    from memvane.route.index_host_route import _source_for_collection as implementation
    return implementation(root, relative)
















def settings_identity_digest(project_root, collections):
    from memvane.route.index_host_route import settings_identity_digest as implementation
    return implementation(project_root, collections)



def wiki_index_roots(collections):
    from memvane.route.index_host_route import wiki_index_roots as implementation
    return implementation(collections)



def selected_collection_roots(project_root, collections):
    from memvane.route.index_host_route import selected_collection_roots as implementation
    return implementation(project_root, collections)


def candidate_paths(cwd):
    from memvane.route.index_host_route import _candidate_paths as implementation
    return implementation(cwd)


def canonical_absolute(value):
    from memvane.route.index_host_route import _canonical_absolute as implementation
    return implementation(value)


def selected_settings_supported(raw, cfg, collection):
    from memvane.route.index_host_route import _selected_settings_supported as implementation
    return implementation(raw, cfg, collection)


def vector_profile(value):
    from memvane.route.index_host_route import _vector_profile as implementation
    return implementation(value)


def decision(state, reason, **details):
    from memvane.route.index_host_route import _decision as implementation
    return implementation(state, reason, **details)


def foreign_format(record, *, marker=False):
    from memvane.route.index_host_route import _foreign_format as implementation
    return implementation(record, marker=marker)


def check_host_bundles(project, marker_re=None, *, min_version=1, mode='fresh_and_cache',
                       prefix='wiki', include_dev=False):
    from memvane.route.host_bundles import WIKI_DISCARD_TRASH_RE, check_host_bundles as implementation
    pattern = WIKI_DISCARD_TRASH_RE if marker_re is None else marker_re
    return implementation(project, pattern, min_version=min_version, mode=mode,
                          prefix=prefix, include_dev=include_dev)


def bundle_fingerprint(project, roots=(), markers=None, *, include_dev=False):
    from memvane.route.host_bundles import bundle_fingerprint as implementation
    return implementation(project, roots, markers, include_dev=include_dev)


def refresh_host_bundles(project, hosts=('claude', 'codex')):
    from memvane.route.host_bundles import refresh_host_bundles as implementation
    return implementation(project, hosts=hosts)


def installed_bundles(project, *, lister=None, cache_on_fresh=False, skip_unrecorded=False):
    from memvane.route.host_bundles import installed_bundles as implementation
    return implementation(project, lister=lister, cache_on_fresh=cache_on_fresh,
                          skip_unrecorded=skip_unrecorded)


def bundle_markers(roots, *, include_dev=False):
    from memvane.route.host_bundles import bundle_markers as implementation
    return implementation(roots, include_dev=include_dev)


def bundle_evidence(path, *, strict, include_dev=False, limit=None, read_fn=None):
    from memvane.route.host_bundles import _EVIDENCE_LIMIT, bundle_evidence as implementation
    return implementation(path, strict=strict, include_dev=include_dev,
                          limit=_EVIDENCE_LIMIT if limit is None else limit, read_fn=read_fn)


def host_records_stamp(host, account, project, executable):
    from memvane.route.host_bundles import records_stamp as implementation
    return implementation(host, account, project, executable)


def host_listing_command(argv, account, project):
    from memvane.route.host_bundles import listing_command as implementation
    return implementation(argv, account, project)


def read_host_cache(account, host, kind, project):
    from memvane.route.host_bundles import read_cache as implementation
    return implementation(account, host, kind, project)


def write_host_cache(account, host, kind, project, row):
    from memvane.route.host_bundles import write_cache as implementation
    return implementation(account, host, kind, project, row)


def select_host_bundles(host, value, account, project, *, single):
    from memvane.route.host_bundles import select_host_bundles as implementation
    return implementation(host, value, account, project, single=single)


def claude_load_roots(account):
    from memvane.route.host_bundles import claude_load_roots as implementation
    return implementation(account)
