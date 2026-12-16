"""Match one project-root Git ignore policy against physical path components."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re
import warnings


MAX_PATTERNS = 200
MAX_PATTERN_BYTES = 4096
_TOKENS = re.compile(r"\\.|\[(?:[!^]?\])?(?:\\.|[^\]\\])*\]|\*+|.", re.S)
_CLASS_TOKEN = re.compile(r"\\.|.", re.S)


class UnsupportedPattern(ValueError):
    """A glob whose behavior is outside the supported grammar."""


def pattern_list(value, *, strict=False):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_PATTERNS:
        return None
    if not all(_valid_line(line) for line in value):
        return None
    if strict and policy(tuple(value)).issues:
        return None
    return list(value)


def _valid_line(line):
    if not isinstance(line, str) or '\x00' in line or '\n' in line:
        return False
    try:
        return len(line.encode('utf-8')) <= MAX_PATTERN_BYTES
    except UnicodeError:
        return False


def _line(raw, *, first=False):
    if first:
        raw = raw.removeprefix('\ufeff')
    raw = raw.removesuffix('\r')
    while raw.endswith(' '):
        escapes = len(raw) - 1 - len(raw[:-1].rstrip('\\'))
        if escapes % 2:
            break
        raw = raw[:-1]
    return raw


def _as_bytes(value):
    return value.encode('utf-8', 'surrogateescape').decode('latin1')


def _class_regex(token):
    body = token[1:-1]
    negated = body[:1] in ('!', '^')
    result = []
    tokens = _CLASS_TOKEN.findall(body[1:] if negated else body)
    for index, part in enumerate(tokens):
        if part == '-' and 0 < index < len(tokens) - 1:
            if ord(tokens[index - 1][-1]) > ord(tokens[index + 1][-1]):
                raise UnsupportedPattern('descending_range')
            result.append('-')
        else:
            result.append(re.escape(part[-1]))
    return '(?!/)[' + ('^' if negated else '') + ''.join(result) + ']'


def _segment_regex(segment, translate):
    output = []
    for token in _TOKENS.findall(segment):
        if token.startswith('[') and re.search(r'(?<!\\)\[:[a-z]+:\]', token):
            raise UnsupportedPattern('posix_character_class')
        if token.startswith('**'):
            raise UnsupportedPattern('embedded_double_star')
        if token.startswith('[') and token.endswith(']') and len(token) > 1:
            output.append(_class_regex(token))
        else:
            output.append(translate(token, 'raise'))
    return ''.join(output)


def _pattern_parts(raw):
    if re.search(r'(?<!\\)(?:\\\\)*\\/', raw):
        raise UnsupportedPattern('escaped_separator')
    directory = raw.endswith('/')
    path = raw[:-1] if directory else raw
    anchored = '/' in path
    parts = path.removeprefix('/').split('/')
    return anchored, directory, parts


def _node_regex(parts, anchored, flags):
    from memvane._vendor.pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

    translate = GitIgnoreSpecPattern._translate_segment_glob
    regex = [] if anchored or parts[0] == '**' else ['(?:[^/]+/)*']
    for index, part in enumerate(parts):
        if part == '**':
            regex.append('(?:[^/]+/)*')
        else:
            regex.append(_segment_regex(part, translate))
            if index < len(parts) - 1:
                regex.append('/')
    return re.compile(''.join(regex) + r'\Z', flags)


def _literal_scope(raw):
    # Only a fully literal anchored ancestor can limit an invalid rule.
    path = raw.lstrip('/')
    if not raw.startswith('/') and '/' not in path.rstrip('/'):
        return None
    prefix = []
    for part in path.split('/')[:-1]:
        if not part or part in ('.', '..') or re.search(r'[\\*?\[]', part):
            break
        prefix.append(part)
    return '/'.join(prefix) or None


@dataclass(frozen=True)
class _Rule:
    regex: re.Pattern | None
    exclude: bool
    directory: bool
    descendants: bool

    def applies(self, path, ancestors, directory):
        if self.directory and not directory:
            return False
        if self.descendants:
            return bool(ancestors) if self.regex is None else any(
                self.regex.fullmatch(ancestor) for ancestor in ancestors)
        return bool(self.regex.fullmatch(path))


def _compile_rule(raw, flags):
    exclude = not raw.startswith('!')
    body = raw if exclude else raw[1:]
    if body in ('', '/'):
        return None
    anchored, directory, parts = _pattern_parts(_as_bytes(body))
    normalized = []
    for part in parts:
        if part != '**' or normalized[-1:] != ['**']:
            normalized.append(part)
    if normalized == ['**']:
        return _Rule(re.compile(r'[^/]+(?:/[^/]+)*\Z', flags), exclude, directory, False)
    descendants = normalized[-1] == '**'
    if descendants:
        normalized.pop()
    regex = _node_regex(normalized, anchored, flags) if normalized else None
    return _Rule(regex, exclude, directory, descendants)


@dataclass(frozen=True)
class _Policy:
    rules: tuple
    uncertain: tuple
    issues: tuple
    flags: int

    def excludes(self, path, directory):
        if self._uncertain(path):
            return True
        if not self.rules:
            return False
        parts = path.split('/')
        parents = []
        for index in range(len(parts)):
            node = '/'.join(parts[:index + 1])
            is_directory = directory or index < len(parts) - 1
            if self._node_excluded(node, parents, is_directory):
                return True
            parents.append(node)
        return False

    def _uncertain(self, path):
        return any(prefix is None or re.match(prefix, path, self.flags) for prefix in self.uncertain)

    def _node_excluded(self, node, parents, directory):
        for rule in reversed(self.rules):
            if rule.applies(node, parents, directory):
                return rule.exclude
        return False


@lru_cache(maxsize=128)
def policy(lines, ignore_case=False):
    """Build ordered node rules and the affected scope of unsupported rules."""
    flags = re.ASCII | (re.IGNORECASE if ignore_case else 0)
    rules, uncertain, issues = [], [], []
    for index, line in enumerate(lines, start=1):
        raw = _line(line, first=index == 1)
        if not raw or raw.startswith('#'):
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', FutureWarning)
                rule = _compile_rule(raw, flags)
        except UnsupportedPattern as error:
            prefix = _literal_scope(raw.removeprefix('!'))
            uncertain.append(re.escape(_as_bytes(prefix)) + r'(?:/|\Z)' if prefix else None)
            issues.append((index, str(error), prefix))
        except (ValueError, re.error):
            # Git ignores malformed globs (e.g. an unclosed class or lone backslash).
            continue
        else:
            if rule is not None:
                rules.append(rule)
    return _Policy(tuple(rules), tuple(uncertain), tuple(issues), flags)


def matches(path, patterns, *, directory=False, ignore_case=False):
    """Evaluate a Git path in the policy; callers supply a contained relative path."""
    if not patterns or not isinstance(path, str):
        return False
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return True
    return policy(tuple(patterns), ignore_case).excludes(_as_bytes(path), directory)
