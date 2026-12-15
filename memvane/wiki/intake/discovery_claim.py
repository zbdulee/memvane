"""The claimed source queue can confirm a delivery before the worker consumes it."""

def acknowledge_claim(decision, rows, *, recheck):
    """Advance the cursor for already claimed work before the compile worker can consume it."""
    from memvane.wiki.intake.discovery_policy import claimed_revisions
    from memvane.wiki.intake.wiki_discovery import (
        STATE_SCHEMA, WORKER_LOCK_SECONDS, _binding, _locked, _paths, _read, _state_doc, _validate_state, _write,
    )

    state_path, _grants, lock = _paths(decision)
    _scope, _inc, _queue, roots, _raw = _binding(decision)
    revisions = claimed_revisions(decision, roots, rows)
    if not revisions:
        return 0
    with _locked(lock, WORKER_LOCK_SECONDS):
        from memvane.wiki.intake.types import DiscoveryBlocked
        try:
            state = _read(state_path)
            if state is None or state.get('schema') != STATE_SCHEMA:
                return 0
            _validate_state(state, decision)
        except DiscoveryBlocked:
            return 0  # Delivery does not depend on the optional cursor.
        pending = state['pending']
        acknowledged = {key: sha for key, sha in revisions.items() if pending.get(key) == sha}
        if not acknowledged:
            return 0
        updated = {**state['rawSnapshot'], **acknowledged}
        pending = {key: sha for key, sha in pending.items() if key not in acknowledged}
        recheck()
        try:
            _write(state_path, _state_doc(decision, state['baseGen'], updated, pending,
                                         state['spentGrants'], policy_digest=state['policyDigest']))
        except (DiscoveryBlocked, OSError):
            return 0
        return len(acknowledged)
