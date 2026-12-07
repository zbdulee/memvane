#!/usr/bin/env python3
"""References from each source file to repository code, for scripts/affected_tests.mjs.

usage: affected_refs.py [--root DIR]

Prints JSON ``{"refs": {"<file>": ["<ref>", ...]}, "unparsed": [{"file", "error"}],
"dynamic": ["<file>", ...], "dynamicCalls": {"<file>": <count>}}`` for every source file under memvane/, entry/,
hermes_adapter/, hooks/, skills/, scripts/ and tests/.

A ref is a dotted module name (``memvane.store.api``, ``tests.e2e.recall_e2e``)
or a path (``hooks/run-hook``, ``tests/e2e/recall_e2e.py``, or a relative
fragment such as ``fixtures/x.py.txt`` that the reader resolves as a suffix).

Python files are read in their declared source encoding and parsed with
``ast``: every import statement at any depth (relative imports resolved, ``from
pkg import name`` also yields ``pkg.name``), every string constant except
docstrings (``mock.patch`` targets, ``import_module`` arguments, subprocess
paths, path fragments), ``Path`` division chains of string constants
(``root / 'skills' / 'logs' / 'scripts' / 'logs.py'``) and ``join(...)``
arguments. Other text files (``.mjs``, shell scripts) are read as text: quoted
path-like strings, quoted segment sequences such as ``join(ROOT, 'tests',
'e2e', 'x.py')``, template-literal prefixes, and ``./``/``../`` paths resolved
against the file's directory.

A quoted string that is exactly the name of a file at the repository root
(``AGENTS.md``, ``README.md``) is a ref too, except in Python under memvane/:
product code and domain tests name those files in the projects they serve or
build. ``Path(__file__).with_name('x')`` is the sibling path ``x`` of the file.

``unparsed`` lists files that could not be read or parsed: their refs are
incomplete. ``dynamic`` lists Python files with an ``import_module`` or
``__import__`` call whose argument is not a string literal, and
``dynamicCalls`` counts those calls per file.
"""
from __future__ import annotations

import argparse
import ast
import json
import os.path
from pathlib import Path
import re
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[1]
SCAN = ('memvane', 'entry', 'hermes_adapter', 'hooks', 'skills', 'scripts', 'tests')
TEXT_SUFFIXES = {'.mjs', '.js', '.sh', ''}
TOPS = ('memvane', 'entry', 'hermes_adapter', 'tests')
_TOPS = '(?:' + '|'.join(TOPS) + ')'
_DIRS = r'(?:memvane|entry|hermes_adapter|hooks|skills|tests|locks|ui|scripts|docs|\.github)'
DOTTED = re.compile(r'(?<![\w./-])' + _TOPS + r'(?:\.[A-Za-z_][A-Za-z0-9_]*)+')
PATH = re.compile(r'(?<![\w.-])' + _DIRS + r'/[A-Za-z0-9_][A-Za-z0-9_./-]*')
_SEG = r'[A-Za-z0-9_.][A-Za-z0-9_.-]*'
PATHLIKE = re.compile(r'^\.{0,2}/?(?:' + _SEG + r'/)+' + _SEG + r'/?$')
SEGMENTS = re.compile(r"""(['"])""" + _SEG + r"""\1(?:\s*,\s*(['"])""" + _SEG + r"""\2)+""")
SEGMENT = re.compile(r"""(['"])(""" + _SEG + r""")\1""")
QUOTED = re.compile(r"""(['"`])([^'"`\s$]{1,200})\1""")
TEMPLATE = re.compile(r'`([^`$\s]+/)\$\{')


def _norm(rel, value):
    """A repository path for a `./` or `../` string in `rel`, the fragment itself otherwise."""
    value = value.rstrip('/')
    if value.startswith(('./', '../')):
        joined = os.path.normpath(os.path.join(os.path.dirname(rel), value)).replace(os.sep, '/')
        return None if joined.startswith('..') else joined
    return value.lstrip('/') or None


def path_refs(rel, value):
    """Refs a string names: repository paths inside it, or the whole string when it is path-like."""
    refs = {match.rstrip('./-') for match in PATH.findall(value)}
    if PATHLIKE.match(value) and '/' in value.strip('/'):
        found = _norm(rel, value)
        if found:
            refs.add(found)
    return refs


def root_refs(text, root_files):
    """Root file names that `text` quotes exactly."""
    return {m.group(2) for m in QUOTED.finditer(text) if m.group(2) in root_files}


def text_refs(rel, text):
    refs = set(DOTTED.findall(text))
    refs.update(match.rstrip('./-') for match in PATH.findall(text))
    for match in QUOTED.finditer(text):
        refs.update(path_refs(rel, match.group(2)))
    for match in SEGMENTS.finditer(text):
        refs.add('/'.join(m.group(2) for m in SEGMENT.finditer(match.group(0))))
    for match in TEMPLATE.finditer(text):
        found = _norm(rel, match.group(1))
        if found and '/' in found:
            refs.add(found)
    return refs


def _docstrings(tree):
    nodes = [tree] + [n for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    found = set()
    for node in nodes:
        body = getattr(node, 'body', [])
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            found.add(id(body[0].value))
    return found


def _module_name(rel):
    parts = list(Path(rel).with_suffix('').parts)
    if parts and parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def _import_from(node, module, is_package):
    base = node.module or ''
    if node.level:
        package = module.split('.') if is_package else module.split('.')[:-1]
        package = package[:len(package) - (node.level - 1)] if node.level - 1 <= len(package) else []
        base = '.'.join(package + ([base] if base else []))
    refs = {base} if base else set()
    refs.update(base + '.' + alias.name if base else alias.name
                for alias in node.names if alias.name != '*')
    return refs


def _string(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _division_chain(node):
    """The trailing string constants of `a / 'x' / 'y'`, joined, when there are at least two."""
    tail = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and _string(node.right) is not None:
        tail.append(_string(node.right))
        node = node.left
    if _string(node) is not None:
        tail.append(_string(node))
    return '/'.join(reversed(tail)) if len(tail) >= 2 else None


def _dynamic(node):
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    return name in ('import_module', '__import__') and node.args and _string(node.args[0]) is None


def _with_name(rel, node):
    """The sibling path of `rel` that `x.with_name('<name>')` names, or None."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == 'with_name' and len(node.args) == 1:
        name = _string(node.args[0])
        if name and '/' not in name:
            return _norm(rel, './' + name)
    return None


def python_refs(rel, text, root_files=frozenset()):
    """`(refs, dynamic calls)` of one Python source."""
    tree = ast.parse(text, filename=rel)
    module = _module_name(rel)
    is_package = rel.endswith('__init__.py')
    skip = _docstrings(tree)
    refs, dynamic = set(), 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            refs.update(_import_from(node, module, is_package))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            refs.update(text_refs(rel, node.value) if '\n' in node.value else
                        set(DOTTED.findall(node.value)) | path_refs(rel, node.value))
            if node.value in root_files:
                refs.add(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            chain = _division_chain(node)
            if chain:
                refs.update(path_refs(rel, chain) or {chain})
        elif isinstance(node, ast.Call):
            dynamic += 1 if _dynamic(node) else 0
            sibling = _with_name(rel, node)
            if sibling:
                refs.add(sibling)
            parts = [_string(arg) for arg in node.args]
            run = []
            for part in parts + [None]:
                if part is not None:
                    run.append(part)
                    continue
                if len(run) >= 2:
                    refs.add('/'.join(run))
                run = []
    return refs, dynamic


def source_files(root):
    for top in SCAN:
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*')):
            rel = path.relative_to(root)
            if (not path.is_file() or path.is_symlink() or '__pycache__' in rel.parts
                    or 'node_modules' in rel.parts or any(p.startswith('.') for p in rel.parts)):
                continue
            if path.suffix == '.py' or path.suffix in TEXT_SUFFIXES and (
                    path.suffix or top in ('hooks', 'skills')):
                yield rel.as_posix(), path


def _keep(ref, root_files):
    return '/' in ref or ref.split('.')[0] in TOPS or ref in root_files


def scan(root):
    refs, unparsed, dynamic, calls = {}, [], [], {}
    root_files = frozenset(p.name for p in root.iterdir() if p.is_file() and not p.is_symlink())
    for rel, path in source_files(root):
        found, dynamic_calls = set(), 0
        try:
            if path.suffix == '.py':
                # tokenize.open honours a PEP 263 coding declaration.
                with tokenize.open(str(path)) as handle:
                    found, dynamic_calls = python_refs(
                        rel, handle.read(), frozenset() if rel.startswith('memvane/') else root_files)
            else:
                text = path.read_text(encoding='utf-8')
                found = text_refs(rel, text) | root_refs(text, root_files)
                # In JavaScript and shell text `entry.` is a variable, not the entry package.
                found = {r for r in found if not r.startswith('entry.')}
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            unparsed.append({'file': rel, 'error': type(exc).__name__})
            try:
                found = text_refs(rel, path.read_text(encoding='utf-8', errors='replace'))
            except OSError:
                found = set()
        if dynamic_calls:
            dynamic.append(rel)
            calls[rel] = dynamic_calls
        refs[rel] = sorted(r for r in found if _keep(r, root_files))
    return {'refs': refs, 'unparsed': unparsed, 'dynamic': dynamic, 'dynamicCalls': calls}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=str(ROOT))
    args = parser.parse_args(argv)
    json.dump(scan(Path(args.root).resolve()), sys.stdout, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
