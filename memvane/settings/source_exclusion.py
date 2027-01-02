"""Shared eligibility for raw sources and the paths cited by wiki cards."""

import os
import stat
import sys
from unicodedata import normalize


def excluded_source(path: str, skip_paths, *, wiki_source=False, directory=False,
                    ignore_case=False) -> bool:
    if wiki_source and isinstance(path, str) and any(char in path for char in ('\x85', '\u2028', '\u2029')):
        return True
    if isinstance(skip_paths, dict):
        if skip_paths.get('root') is not None:
            try:
                path = physical_source_path(skip_paths['root'], path)
            except (OSError, ValueError):
                return True
        path = _git_spelling(path, skip_paths)
        return any(excluded_source(path, rules, wiki_source=wiki_source, directory=directory,
                                   ignore_case=skip_paths['ignoreCase'])
                   for rules in skip_paths['lists'])
    if not isinstance(skip_paths, (list, tuple)) or not skip_paths:
        return False
    if ignore_case is None:
        return True  # A Git checkout's policy could not be observed.
    from memvane.settings.skip_patterns import matches
    return matches(path, skip_paths, directory=directory, ignore_case=ignore_case)


def source_policy(root, rules, *, inherited=(), deadline=None, physical=False, required=False):
    """The observed rules. An unreadable Git setting excludes every path, which only holds a reader back.

    A caller whose answer is recorded for good passes ``required`` and gets ``SkipPolicyUnavailable``.
    """
    lists = [list(patterns) for patterns in (inherited, rules) if patterns]
    if not lists:
        return ()
    observed = {'lists': lists, 'ignoreCase': ignore_case_at(root, deadline=deadline)}
    if sys.platform == 'darwin':
        precompose = _git_boolean(root, 'core.precomposeunicode', deadline=deadline)
        if precompose is None:
            observed['ignoreCase'] = None
        elif precompose:
            observed['unicodeRoot'] = str(root)
    if required and observed['ignoreCase'] is None:
        from memvane.settings.types import SkipPolicyUnavailable
        raise SkipPolicyUnavailable('source_policy_unavailable')
    if physical:
        observed['root'] = str(root)
    return observed


def _git_spelling(path, policy):
    root = policy.get('unicodeRoot')
    if not root or not isinstance(path, str) or path.isascii():
        return path
    composed = normalize('NFC', path)
    if composed == path:
        return path
    try:
        if physical_source_path(root, composed) == path:
            return composed
        if not os.path.lexists(os.path.join(root, path)):
            return composed
    except (OSError, ValueError):
        pass
    return path


def _name_key(name):
    return normalize('NFD', name).casefold()


def _physical_entry(parent, name, entry):
    names = os.listdir(parent)
    if name in names:
        return name
    key = _name_key(name)
    candidates = []
    for candidate in names:
        if _name_key(candidate) != key:
            continue
        current = os.stat(candidate, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == (entry.st_dev, entry.st_ino):
            candidates.append(candidate)
    if len(candidates) != 1:
        raise ValueError('source_alias_unproved')
    return candidates[0]


def physical_source_path(root, path):
    """Prove each existing component; preserve the suffix of a missing source."""
    if not isinstance(path, str):
        raise ValueError('source_path_invalid')
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('source_path_invalid')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    physical = []
    try:
        device = os.fstat(fd).st_dev
        for index, part in enumerate(parts):
            try:
                entry = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return '/'.join([*physical, *parts[index:]])
            if entry.st_dev != device or stat.S_ISLNK(entry.st_mode):
                raise ValueError('source_path_invalid')
            name = _physical_entry(fd, part, entry)
            physical.append(name)
            if index < len(parts) - 1:
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                observed = os.fstat(fd)
                if (observed.st_dev, observed.st_ino) != (entry.st_dev, entry.st_ino):
                    raise ValueError('source_component_changed')
        return '/'.join(physical)
    finally:
        os.close(fd)


def ignore_case_at(root, *, deadline=None):
    return _git_boolean(root, 'core.ignorecase', deadline=deadline)


def _git_boolean(root, name, *, deadline):
    from pathlib import Path
    from memvane.kernel.paths import GitUnavailable, find_dotgit, run_git

    root = Path(root)
    if find_dotgit(root) is None:
        return False
    try:
        result = run_git(['config', '--includes', '--type=bool', '--get', name],
                         root, ok=(0, 1), deadline=deadline)
    except GitUnavailable:
        return None
    if result.returncode == 1 and not (result.stdout or result.stderr):
        return False
    if result.returncode == 0 and result.stdout in (b'true\n', b'false\n'):
        return result.stdout == b'true\n'
    return None
