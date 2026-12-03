"""Dashboard preferences and the auto-open record under ``<state base>/ui`` (0600 files).

Reading never creates anything. A missing, unsafe or malformed preferences
file reads as the defaults with ``status`` naming why (fail-closed: the
auto-open switch stays off). ``update`` validates every key before it writes.
"""
from __future__ import annotations

from memvane.ui import platform_io
from memvane.ui.types import (AUTO_OPEN_FILE, AUTO_OPEN_SCHEMA, AUTO_OPEN_SCOPES, BASE_PREFERENCES,
                              DEFAULT_PREFERENCES, FEEDBACK_PREFERENCE, FEEDBACK_PREFERENCES_FILE,
                              PREFERENCE_BOOLS, PREFERENCE_RANGES, PREFERENCES_FILE, PREFERENCES_LOCK_FILE)


class PreferenceError(ValueError):
    """A preference change is invalid; the message is a fixed code."""


def preferences_path(home=None, *, create=False):
    return platform_io.ui_dir(home, create=create) / PREFERENCES_FILE


def _valid(key, value):
    if key in PREFERENCE_BOOLS:
        return isinstance(value, bool)
    if key in PREFERENCE_RANGES:
        low, high = PREFERENCE_RANGES[key]
        return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    if key == 'autoOpenScope':
        return value in AUTO_OPEN_SCOPES
    return key == 'schema' and value == DEFAULT_PREFERENCES['schema']


def _load_base(home):
    """Legacy preferences, read status and whether the file needs its inline opt-in removed."""
    current = dict(BASE_PREFERENCES)
    try:
        stored = platform_io.read_private_json(preferences_path(home))
    except FileNotFoundError:
        return current, 'absent', False
    except platform_io.UiStateRefused as exc:
        return current, str(exc), False
    if stored is None:
        return current, 'absent', False
    inline = FEEDBACK_PREFERENCE in stored
    stored.pop(FEEDBACK_PREFERENCE, None)
    if set(stored) - set(BASE_PREFERENCES) or not all(_valid(k, v) for k, v in stored.items()):
        return current, 'ui_preferences_invalid', inline
    current.update(stored)
    return current, 'ok', inline


def _feedback_enabled(directory):
    try:
        stored = platform_io.read_private_json(directory / FEEDBACK_PREFERENCES_FILE)
    except platform_io.UiStateRefused:
        return False
    return stored == {FEEDBACK_PREFERENCE: True} and stored[FEEDBACK_PREFERENCE] is True


def load(home=None):
    """``(preferences, status)`` with the feedback opt-in read from its own file."""
    current, status, _ = _load_base(home)
    try:
        enabled = _feedback_enabled(platform_io.ui_dir(home))
    except (FileNotFoundError, platform_io.UiStateRefused):
        enabled = False
    return {**current, FEEDBACK_PREFERENCE: enabled}, status


def update(changes, home=None):
    """Validate changes and replace each affected preference file atomically."""
    if not isinstance(changes, dict) or not changes:
        raise PreferenceError('ui_preferences_empty')
    for key, value in changes.items():
        if key == 'schema' or key not in DEFAULT_PREFERENCES:
            raise PreferenceError('ui_preferences_unknown_key')
        if not _valid(key, value):
            raise PreferenceError('ui_preferences_invalid_value')
    try:
        directory = platform_io.ui_dir(home, create=True)
    except platform_io.UiStateRefused as exc:
        raise PreferenceError(str(exc)) from exc
    with platform_io.server_lock(directory / PREFERENCES_LOCK_FILE):
        return _update_files(directory, changes, home)


def _update_files(directory, changes, home):
    current, status, inline = _load_base(home)
    base_changes = {key: value for key, value in changes.items() if key != FEEDBACK_PREFERENCE}
    if base_changes or (inline and status == 'ok'):
        if status not in ('ok', 'absent', 'ui_preferences_invalid', 'ui_file_malformed'):
            raise PreferenceError(status)
        current.update(base_changes)
        platform_io.write_private_json(directory / PREFERENCES_FILE, current)
    if FEEDBACK_PREFERENCE in changes:
        enabled = changes[FEEDBACK_PREFERENCE]
        platform_io.write_private_json(directory / FEEDBACK_PREFERENCES_FILE, {FEEDBACK_PREFERENCE: enabled})
    else:
        enabled = _feedback_enabled(directory)
    return {**current, FEEDBACK_PREFERENCE: enabled}


def auto_open_state(home=None):
    """``{lastAutoOpenAt, lastUserClosedAt}`` (epoch seconds or None); unreadable reads as empty."""
    empty = {'schema': AUTO_OPEN_SCHEMA, 'lastAutoOpenAt': None, 'lastUserClosedAt': None}
    try:
        stored = platform_io.read_private_json(platform_io.ui_dir(home) / AUTO_OPEN_FILE)
    except (FileNotFoundError, platform_io.UiStateRefused):
        return empty
    if not stored or stored.get('schema') != AUTO_OPEN_SCHEMA:
        return empty
    for key in ('lastAutoOpenAt', 'lastUserClosedAt'):
        value = stored.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            empty[key] = float(value)
    return empty


def record_auto_open(home=None, *, opened_at=None, closed_at=None):
    """Store the given times next to the kept ones; the record outlives an idle shutdown."""
    state = auto_open_state(home)
    if opened_at is not None:
        state['lastAutoOpenAt'] = float(opened_at)
    if closed_at is not None:
        state['lastUserClosedAt'] = float(closed_at)
    platform_io.write_private_json(platform_io.ui_dir(home, create=True) / AUTO_OPEN_FILE, state)
    return state
