"""Recoverable age-prune intent and per-source receipts in the pipeline ledger."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from memvane.wiki.pipeline.publish import _sha256_file
from memvane.wiki.pipeline.records import _pruned_key, _pruned_receipt_applies
from memvane.wiki.pipeline.store import open_pipeline
from memvane.wiki.pipeline.types import PRUNE_INTENT_KIND, PRUNED_REVISION_KIND

_TEMP = re.compile(r'\.prune-[a-f0-9]{32}\.tmp\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')
_MAX_CARD_BYTES = 5_000_000
LEGACY_PRUNE_REASON = 'pruned_by_age'


def intent_paths(root: Path, intent: dict) -> tuple[Path, Path]:
    target = Path(intent['targetPath'])
    name = intent['tempName']
    if (target.is_absolute() or not target.parts or '..' in target.parts
            or not _TEMP.fullmatch(name) or not _SHA.fullmatch(intent['cardSha'])
            or type(intent['inode']) is not int or intent['inode'] <= 0):
        raise ValueError('prune_intent_invalid')
    live = root / target
    if live.parent.resolve() != live.parent:
        raise ValueError('prune_parent_changed')
    return live, live.with_name(name)


def prune_files(root: Path, intent: dict) -> tuple[Path, Path, bool]:
    live, temp = intent_paths(root, intent)
    try:
        info = temp.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CARD_BYTES:
            return live, temp, False
        return live, temp, _sha256_file(temp) == (intent['inode'], intent['cardSha'])
    except OSError:
        return live, temp, False


def detached_matches(root: Path, intent: dict) -> bool:
    try:
        return prune_files(root, intent)[2]
    except (OSError, KeyError, ValueError, TypeError):
        return False


def _put(cur, kind, key, sha, payload):
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
        'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
        (kind, key, sha, json.dumps(payload, separators=(',', ':')), time.time_ns()),
    )


def record_pruned_revisions(root, target_path, revisions, *, deleted, identity) -> bool:
    identity = {**identity, 'targetPath': target_path}
    root = Path(root)
    try:
        intent_paths(root, identity)
        if deleted and not detached_matches(root, identity):
            return False
        state = 'deleted' if deleted else 'prepared'
        with open_pipeline(root) as store, store._write_tx() as cur:
            prior = store.get_suppression(PRUNE_INTENT_KIND, target_path)
            if deleted:
                if not prior or prior['payload'].get('tempName') != identity['tempName']:
                    return False
            elif prior:
                return False
            _put(cur, PRUNE_INTENT_KIND, target_path, identity['cardSha'],
                 {**identity, 'revisions': revisions, 'state': state})
            for revision in revisions:
                path_key = _pruned_key(revision)
                existing = store.get_suppression(PRUNED_REVISION_KIND, path_key)
                if (existing and existing['payload'].get('tempName') != identity['tempName']
                        and _pruned_receipt_applies(root, existing, revision)):
                    continue
                compat = revision.get('compatHash')
                if compat:
                    legacy = store.get_suppression('verify', revision['path'])
                    if legacy and legacy['payload'].get('reason') != LEGACY_PRUNE_REASON:
                        raise ValueError('prune_verify_suppression_conflict')
                    _put(cur, 'verify', revision['path'], compat, {
                        'reason': LEGACY_PRUNE_REASON, 'sha256': revision['sha256'], 'tempName': identity['tempName'],
                    })
                _put(cur, PRUNED_REVISION_KIND, path_key, revision['sha256'], {**identity, 'state': state})
        return True
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
        return False


def pending_prunes(root) -> list[dict]:
    try:
        with open_pipeline(root, readonly=True) as store:
            rows = store._conn.execute(
                'SELECT payload_json FROM suppressions WHERE kind = ? ORDER BY key', (PRUNE_INTENT_KIND,),
            ).fetchall()
            return [json.loads(row[0]) for row in rows]
    except FileNotFoundError:
        return []


def clear_prune_intent(root, intent) -> None:
    with open_pipeline(root) as store, store._write_tx() as cur:
        key = intent['targetPath']
        prior = store.get_suppression(PRUNE_INTENT_KIND, key)
        if not prior or prior['payload'].get('tempName') != intent['tempName']:
            return
        cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', (PRUNE_INTENT_KIND, key))
        if prior['payload']['state'] != 'prepared':
            return
        for revision in intent['revisions']:
            path_key = _pruned_key(revision)
            row = store.get_suppression(PRUNED_REVISION_KIND, path_key)
            if row and row['payload'].get('state') == 'prepared' and row['payload'].get('tempName') == intent['tempName']:
                cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', (PRUNED_REVISION_KIND, path_key))
            legacy = store.get_suppression('verify', revision['path'])
            if (legacy and legacy['payload'].get('reason') == LEGACY_PRUNE_REASON
                    and legacy['payload'].get('tempName') == intent['tempName']):
                cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', ('verify', revision['path']))


def _other_receipts(store, revision, regenerate):
    prefix = revision['path'] + '\n'
    key = _pruned_key(revision)
    rows = store._conn.execute(
        'SELECT key FROM suppressions WHERE kind = ? AND key >= ? AND key < ?',
        (PRUNED_REVISION_KIND, prefix, prefix + '\U0010ffff'),
    ).fetchall()
    return [row[0] for row in rows if regenerate or row[0] != key]


def _stale_legacy(store, revision, regenerate):
    row = store.get_suppression('verify', revision['path'])
    return bool(row and row['payload'].get('reason') == LEGACY_PRUNE_REASON
                and (regenerate or row['payload'].get('sha256') != revision['sha256']))


def observe_pruned_source(root, revision, regenerate) -> bool:
    """A different observation or explicit recovery breaks age-prune continuity."""
    key = _pruned_key(revision)
    with open_pipeline(root, readonly=True) as store:
        stale = _other_receipts(store, revision, regenerate)
        legacy = _stale_legacy(store, revision, regenerate)
        if not (stale or legacy):
            row = store.get_suppression(PRUNED_REVISION_KIND, key)
            return not regenerate and _pruned_receipt_applies(root, row, revision)
    with open_pipeline(root) as store, store._write_tx() as cur:
        stale = _other_receipts(store, revision, regenerate)
        if stale:
            cur.executemany('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                            ((PRUNED_REVISION_KIND, item) for item in stale))
        if _stale_legacy(store, revision, regenerate):
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', ('verify', revision['path']))
        row = store.get_suppression(PRUNED_REVISION_KIND, key)
        return not regenerate and _pruned_receipt_applies(root, row, revision)
