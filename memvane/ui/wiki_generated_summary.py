"""Generated-card summary and verify-outcome helpers for the Wiki browser UI."""
from __future__ import annotations


def _source_hash_of(text):
    from memvane.wiki.card import types as card_types
    match = card_types.AUTO_START_RE.search(text) if isinstance(text, str) else None
    return match.group(1) if match else None


def match_card_outcome(index, rel, card_sha256, revisions, *, source_hash=None):
    """Revision-bound verify outcome for ``rel``, or None when no matching record exists."""
    from memvane.wiki.verify import api as verify
    if not card_sha256:
        return None
    try:
        found = verify.match_verify_outcome(
            index, f'.memvane/wiki/{rel}', card_sha256, revisions, source_hash=source_hash)
    except Exception:  # noqa: BLE001 - unreadable outcome reads as none
        return None
    return found if isinstance(found, dict) else None


def verify_outcome_of(outcomes, rel):
    """The outcome of the card at wiki-relative ``rel``, or None."""
    outcome = outcomes.get(f'.memvane/wiki/{rel}')
    return outcome if isinstance(outcome, dict) else None


def _verify_fields_of(outcome):
    return {
        'verifyVerdict': outcome.get('verdict') if outcome else None,
        'verifyResult': outcome.get('result') if outcome else None,
        'verifyJobState': outcome.get('jobState') if outcome else None,
        'verifyJobReason': outcome.get('jobReason') if outcome else None,
    }


QUICK_HEAD_BYTES = 2048


def head_is_generated(head):
    """The generated-status prefix check on a card's first ``QUICK_HEAD_BYTES`` bytes."""
    head = head[:QUICK_HEAD_BYTES]
    return b'status: generated' in head or b'status: "generated"' in head or b"status: 'generated'" in head


def _quick_is_generated(path):
    try:
        with open(path, 'rb') as handle:
            head = handle.read(QUICK_HEAD_BYTES)
    except OSError:
        return False
    return head_is_generated(head)


class OutcomeIndex:
    """Verify outcomes of the cards one list request matches.

    ``load(target_paths)`` returns a ``verify_outcome_index`` of only those cards,
    ``load(None)`` the whole index. A card's outcome reads only its own entries,
    so either gives each card the outcome the whole index gives it. A read that
    failed (``readFailed``) leaves the cards it named without outcome, as a
    failed whole-index read did, and never replaces what an earlier read found.
    """

    def __init__(self, load):
        self._load = load
        self.index = {'jobs': {}, 'verdicts': {}, 'logs': {}}
        self.loaded = set()
        self.complete = False
        self.reads = 0

    def covers(self, rel):
        return self.complete or rel in self.loaded

    def _read(self, target_paths):
        self.reads += 1
        found = self._load(target_paths)
        return found if isinstance(found, dict) and not found.get('readFailed') else None

    def ensure(self, rels):
        missing = sorted({rel for rel in rels if not self.covers(rel)})
        if not missing:
            return
        found = self._read([f'.memvane/wiki/{rel}' for rel in missing])
        if found is not None:
            for key, value in found.items():
                if isinstance(value, dict):
                    self.index.setdefault(key, {}).update(value)
                else:
                    self.index[key] = value
        self.loaded.update(missing)

    def ensure_all(self):
        if self.complete:
            return
        found = self._read(None)
        if found is not None:
            self.index = found
        self.complete = True

    def match(self, rel, card_sha256, revisions, source_hash):
        return match_card_outcome(self.index, rel, card_sha256, revisions, source_hash=source_hash)


# The last five close a review without an answer; a person can still ask for a new review.
HALTED_RESULTS = ('requeue_exhausted', 'invalid_verdict', 'invalid_extractor_json',
                  'review_unreturned_entry_unproved', 'review_transport_exhausted', 'review_no_unreturned_entry',
                  'review_evidence_missing', 'review_recovery_interrupted')


def _is_halted_outcome(outcome):
    if not outcome:
        return False
    return ((outcome.get('jobState') == 'dropped' and outcome.get('jobReason') == 'requeue_exhausted')
            or outcome.get('result') in HALTED_RESULTS)


def _is_legacy_unverified(outcome):
    return bool(outcome and outcome.get('result') == 'legacy_history_unverified')


def _is_publish_held(outcome):
    return bool(outcome and outcome.get('result') == 'publish_held')


def _generated_bucket(meta, outcome):
    if meta['status'] != 'generated':
        return None
    job_state = outcome.get('jobState') if outcome else None
    if job_state in ('queued', 'claimed', 'deferred'):
        return 'openJobs'
    sr = meta['staleReason']
    nrev = meta['_revCount']
    if sr == 'source_deleted' and nrev <= 1:
        return 'sourceDeleted'
    if sr is not None or (outcome and outcome.get('verdict') == 'fail'):
        return 'recompileEligible'
    if (nrev == 0 or meta['hidden'] or _is_halted_outcome(outcome) or _is_legacy_unverified(outcome)
            or (outcome and (outcome.get('verdict') in ('inconclusive', 'pass')
                             or outcome.get('result') == 'verified'))):
        return 'unactionable'
    return 'reverifyEligible'


def _empty_generated_summary():
    return {
        'total': 0, 'reverifyEligible': 0, 'recompileEligible': 0,
        'openJobs': 0, 'sourceDeleted': 0, 'unactionable': 0,
        'queuedJobs': 0, 'runningJobs': 0, 'deferredJobs': 0,
        'publishHeld': 0,
        'verdictFailed': 0, 'verdictInconclusive': 0, 'verdictPassedMismatch': 0,
        'haltedJobs': 0, 'legacyUnverified': 0,
        'awaitingQueue': 0, 'staleSourceChanged': 0, 'skippedHidden': 0,
    }


_VERDICT_KEYS = {'fail': 'verdictFailed', 'inconclusive': 'verdictInconclusive', 'pass': 'verdictPassedMismatch'}


def _open_detail_key(outcome):
    job_state = outcome.get('jobState') if outcome else None
    if job_state == 'claimed':
        return 'runningJobs'
    if job_state == 'deferred' or (job_state == 'queued' and bool(outcome.get('jobReason'))):
        return 'deferredJobs'
    return 'queuedJobs' if job_state == 'queued' else None


def _closed_detail_key(meta, outcome):
    verdict = outcome.get('verdict') if outcome else None
    result = outcome.get('result') if outcome else None
    if _is_publish_held(outcome):
        return 'publishHeld'
    if verdict in _VERDICT_KEYS:
        return _VERDICT_KEYS[verdict]
    if result == 'verified':
        return 'verdictPassedMismatch'
    if _is_halted_outcome(outcome):
        return 'haltedJobs'
    if _is_legacy_unverified(outcome):
        return 'legacyUnverified'
    if meta['staleReason'] == 'source_changed':
        return 'staleSourceChanged'
    if outcome is None and meta['staleReason'] is None and meta['_revCount'] > 0 and not meta['hidden']:
        return 'awaitingQueue'
    return None


def _record_generated_detail(summary, meta, outcome):
    open_key = _open_detail_key(outcome)
    if open_key is not None:
        summary[open_key] += 1
        return
    if meta['hidden']:
        summary['skippedHidden'] += 1
    closed_key = _closed_detail_key(meta, outcome)
    if closed_key is not None:
        summary[closed_key] += 1


def _record_generated(summary, meta):
    outcome = meta['_outcome']
    bucket = _generated_bucket(meta, outcome)
    if bucket is not None:
        summary['total'] += 1
        summary[bucket] += 1
        _record_generated_detail(summary, meta, outcome)
