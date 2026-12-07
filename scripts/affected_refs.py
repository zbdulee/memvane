#!/usr/bin/env python3
"""References from each source file to repository code, for scripts/affected_tests.mjs.

usage: affected_refs.py [--root DIR]

Prints JSON ``{"<file>": ["<ref>", ...], ...}`` for every tracked-shape source
file under memvane/, entry/, hermes_adapter/, hooks/, skills/ and tests/.
A ref is a dotted module name (``memvane.store.api``, ``tests.e2e.recall_e2e``)
or a repository path (``hooks/run-hook``, ``tests/e2e/recall_e2e.py``).

Python files are parsed with ``ast``: every import statement at any depth
(relative imports resolved, ``from pkg import name`` also yields
``pkg.name``) and every string constant except docstrings (``mock.patch``
targets, ``import_module`` arguments, subprocess paths). Other text files
(``.mjs``, shell scripts) are read as text. In both, a sequence of quoted
segments such as ``join(ROOT, 'tests', 'e2e', 'x.py')`` counts as the joined
path. The result over-approximates the import graph, which is the safe
direction for selecting tests.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
SCAN = ('memvane', 'entry', 'hermes_adapter', 'hooks', 'skills', 'tests')
TEXT_SUFFIXES = {'.mjs', '.js', '.sh', ''}
TOPS = ('memvane', 'entry', 'hermes_adapter', 'tests')
_TOPS = '(?:' + '|'.join(TOPS) + ')'
_DIRS = r'(?:memvane|entry|hermes_adapter|hooks|skills|tests|locks|ui|scripts)'
DOTTED = re.compile(r'(?<![\w./-])' + _TOPS + r'(?:\.[A-Za-z_][A-Za-z0-9_]*)+')
PATH = re.compile(r'(?<![\w.-])' + _DIRS + r'/[A-Za-z0-9_][A-Za-z0-9_./-]*')
SEGMENTS = re.compile(r"""(['"])(""" + _DIRS + r""")\1((?:\s*,\s*(['"])[A-Za-z0-9_][A-Za-z0-9_.-]*\4)+)""")
SEGMENT = re.compile(r"""(['"])([A-Za-z0-9_][A-Za-z0-9_.-]*)\1""")


def text_refs(text):
    refs = set(DOTTED.findall(text))
    refs.update(match.rstrip('./-') for match in PATH.findall(text))
    for match in SEGMENTS.finditer(text):
        tail = [m.group(2) for m in SEGMENT.finditer(match.group(3))]
        refs.add('/'.join([match.group(2)] + tail))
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


def python_refs(rel, text):
    tree = ast.parse(text, filename=rel)
    module = _module_name(rel)
    is_package = rel.endswith('__init__.py')
    skip = _docstrings(tree)
    refs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            refs.update(_import_from(node, module, is_package))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            refs.update(text_refs(node.value))
    return refs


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


def scan(root):
    result = {}
    for rel, path in source_files(root):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        try:
            refs = python_refs(rel, text) if path.suffix == '.py' else text_refs(text)
        except SyntaxError:
            # A file Python cannot parse (a guard fixture, an older syntax) is read as text.
            refs = text_refs(text)
        if path.suffix != '.py':
            # In JavaScript and shell text `entry.` is a variable, not the entry package.
            refs = {r for r in refs if not r.startswith('entry.')}
        result[rel] = sorted(r for r in refs if '/' in r or r.split('.')[0] in TOPS)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=str(ROOT))
    args = parser.parse_args(argv)
    json.dump(scan(Path(args.root).resolve()), sys.stdout, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
