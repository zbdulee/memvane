#!/usr/bin/env python3
"""References from each source file to repository code, for scripts/affected_tests.mjs.

usage: affected_refs.py [--root DIR]

Prints JSON ``{"refs": {"<file>": ["<ref>", ...]}, "unparsed": [{"file", "error"}],
"dynamic": {"<file>": [<line>, ...]}, "targets": {...}, "commands": {...},
"launches": [...], "entry": [...], "entryUnknown": [...]}`` for every source file under memvane/, entry/,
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
arguments. Other text files (``.mjs``, shell scripts) are read as text without
their whole-line comments (``//``, ``/* */``, shell ``#``): quoted
path-like strings, quoted segment sequences such as ``join(ROOT, 'tests',
'e2e', 'x.py')``, template-literal prefixes, and ``./``/``../`` paths resolved
against the file's directory.

A quoted string that is exactly the name of a file at the repository root
(``AGENTS.md``, ``README.md``) is a ref too, except in Python under memvane/:
product code and domain tests name those files in the projects they serve or
build. ``Path(__file__).with_name('x')`` is the sibling path ``x`` of the file.

``unparsed`` lists files that could not be read or parsed: their refs are
incomplete. ``dynamic`` maps a file to the lines of its import calls whose
module name the scanner cannot prove comes from string literals of the file:
``importlib.import_module`` and ``__import__`` under any local name, with a
positional or ``name=`` argument, and a JavaScript ``import(...)`` or
``require(...)`` of anything but one plain string. A name taken from a literal
table of the file (``TARGETS[...]``, split or partitioned) is proven.

``targets`` maps each command of the TARGETS table of entry/run.py to its
``module``, its ``file`` and the ``refs`` running its function can reach: the
module's import-time code, the function and the module's own functions and
classes it names (null when the function is not found).
``commands`` maps a file to the commands its strings (Python) or text name as
whole words; ``launches`` lists Python files that start a process (subprocess,
os.exec*/spawn*, runpy, asyncio subprocesses, entry_argv), ``entry`` those
that call ``entry_argv`` or ``HostBundle.entry``, and ``entryUnknown`` those
that pass a computed command other than a parameter of such a wrapper.
``executed`` maps a Python file to what it runs: the entry-point paths
(entry/, hooks/, hermes_adapter/, skills/) and the commands named in a scope
(a function, or the import-time code) that starts a process, plus the literal
command of each entry call (every command an f-string prefix starts). A
detached ``Popen`` (``start_new_session=True``, stdout and stderr to DEVNULL,
its process object dropped) starts nothing the scope reads, so it does not
make its scope a launching one.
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


def strip_comments(rel, text):
    """`text` with its whole-line comments blanked, line numbers kept: `//` and `/* */` in JavaScript,
    `#` in shell. A comment runs nothing, so a path it mentions is no reference. Comments after code
    on the same line stay: telling them from `//` inside a string needs a tokenizer."""
    script = rel.endswith(('.mjs', '.js', '.cjs'))
    lines, block = text.split('\n'), False
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if block or script and stripped.startswith('/*'):
            end = line.find('*/', 0 if block else line.find('/*') + 2)
            block = end < 0
            lines[i] = '' if block else line[end + 2:]
        elif stripped.startswith('//' if script else '#'):
            lines[i] = ''
    return '\n'.join(lines)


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


LAUNCH_MODULES = ('subprocess', 'os', 'runpy', 'asyncio')
LAUNCH_CALLS = frozenset((
    'run', 'Popen', 'call', 'check_call', 'check_output', 'getoutput', 'getstatusoutput', 'system', 'popen',
    'execv', 'execve', 'execvp', 'execvpe', 'execl', 'execle', 'execlp', 'execlpe', 'spawnv', 'spawnve',
    'spawnvp', 'spawnvpe', 'spawnl', 'spawnle', 'spawnlp', 'spawnlpe', 'posix_spawn', 'posix_spawnp',
    'run_path', 'run_module', 'create_subprocess_exec', 'create_subprocess_shell',
))
# Calls that build the command line of the plugin entry point from a command name:
# kernel/bundle_paths.entry_argv, runtime/host_bundle.entry_argv and its HostBundle.entry method.
ENTRY_CALLS = frozenset(('entry_argv', 'entry'))
# Methods that keep a traced string a substring of its source.
STRING_METHODS = frozenset(('split', 'rsplit', 'partition', 'rpartition', 'strip', 'lstrip', 'rstrip'))


class _Scope:
    """Names a function (or the module) binds, and the expressions bound to them."""

    def __init__(self, node, parent=None):
        self.parent = parent
        self.params = set()
        self.values = {}
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
                if arg is not None:
                    self.params.add(arg.arg)
        for child in _own_nodes(node):
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    self._bind(target, child.value)
            elif isinstance(child, (ast.AnnAssign, ast.AugAssign)) and child.value is not None:
                self._bind(child.target, child.value if isinstance(child, ast.AnnAssign) else None)
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
                self._bind(child.target, child.iter)
            elif isinstance(child, (ast.With, ast.AsyncWith)):
                for item in child.items:
                    if item.optional_vars is not None:
                        self._bind(item.optional_vars, None)
            elif isinstance(child, ast.NamedExpr):
                self._bind(child.target, child.value)

    def _bind(self, target, value):
        if isinstance(target, ast.Name):
            self.values.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind(element.value if isinstance(element, ast.Starred) else element, value)

    def lookup(self, name):
        """The expressions bound to `name` here or in an enclosing scope; None for a parameter or an unknown name."""
        scope = self
        while scope is not None:
            if name in scope.params:
                return None
            if name in scope.values:
                return scope.values[name]
            scope = scope.parent
        return None


def _own_nodes(node):
    """The nodes of `node`'s body, not entering nested functions or classes."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        yield child
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(child))


def _literal(node, scope, depth=0):
    """Is the value of `node` taken only from string literals of this file (a table, a split of one)?"""
    if depth > 12 or node is None:
        return False
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_literal(e, scope, depth + 1) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is not None and _literal(k, scope, depth + 1) for k in node.keys) and \
            all(_literal(v, scope, depth + 1) for v in node.values)
    if isinstance(node, ast.Subscript):
        return _literal(node.value, scope, depth + 1)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in STRING_METHODS:
        return _literal(node.func.value, scope, depth + 1) and all(_literal(a, scope, depth + 1) for a in node.args)
    if isinstance(node, ast.Name):
        values = scope.lookup(node.id)
        return bool(values) and all(_literal(v, scope, depth + 1) for v in values)
    return False


def _import_names(tree):
    """`(functions, modules)`: local names of importlib.import_module and of the importlib module."""
    functions, modules = {'__import__'}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'importlib':
                    modules.add(alias.asname or 'importlib')
                if alias.name == 'builtins':
                    modules.add(alias.asname or 'builtins')
        elif isinstance(node, ast.ImportFrom) and node.module in ('importlib', 'builtins'):
            for alias in node.names:
                if alias.name in ('import_module', '__import__'):
                    functions.add(alias.asname or alias.name)
    return functions, modules


def _import_call(node, functions, modules):
    """Is `node` a call of importlib.import_module or __import__ under any local name?"""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in functions
    return isinstance(func, ast.Attribute) and func.attr in ('import_module', '__import__') and \
        isinstance(func.value, ast.Name) and func.value.id in modules


def _import_argument(node):
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg == 'name':
            return keyword.value
    return None


def _launch_names(tree):
    """`(modules, functions)`: local names of the process-launching modules and functions."""
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in LAUNCH_MODULES:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module in LAUNCH_MODULES:
            for alias in node.names:
                if alias.name in LAUNCH_CALLS:
                    functions.add(alias.asname or alias.name)
    return modules, functions


def _detached(node):
    """A `Popen(..., start_new_session=True)` whose output goes to DEVNULL and whose process object is
    dropped: the launcher never reads what it runs, so the launched command is no part of its result."""
    keywords = {k.arg: k.value for k in node.keywords}
    session = keywords.get('start_new_session')
    if not (_call_name(node.func) == 'Popen' and isinstance(session, ast.Constant) and session.value is True):
        return False
    return all(isinstance(keywords.get(stream), ast.Attribute) and keywords[stream].attr == 'DEVNULL'
               for stream in ('stdout', 'stderr'))


def _call_name(func):
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None


def _passes_parameter(argument, node, parents):
    """Is `argument` a parameter of an enclosing function that is itself an entry call (a wrapper such as
    runtime/host_bundle.entry_argv)? Its callers pass the command and are read there."""
    while node is not None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {a.arg for a in node.args.posonlyargs + node.args.args if a.arg != 'self'}
            return node.name in ENTRY_CALLS and isinstance(argument, ast.Name) and argument.id in names
        node = parents.get(node)
    return False


def _with_name(rel, node):
    """The sibling path of `rel` that `x.with_name('<name>')` names, or None."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == 'with_name' and len(node.args) == 1:
        name = _string(node.args[0])
        if name and '/' not in name:
            return _norm(rel, './' + name)
    return None


def words(text, names):
    """The names in `names` that `text` holds as whole words (not part of `hook-classify` for `classify`)."""
    return {name for name in names if re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', text)}


def python_refs(rel, text, root_files=frozenset(), commands=frozenset()):
    """`{refs, dynamic, launches, commands, entryUnknown}` of one Python source.

    `dynamic` lists the lines of import calls whose module name is not taken only
    from string literals of the file; `launches` is whether the file starts a
    process; `commands` are the entry-point commands its strings name, and
    `entryUnknown` whether it passes a computed command to `entry_argv`.
    """
    tree = ast.parse(text, filename=rel)
    module = _module_name(rel)
    is_package = rel.endswith('__init__.py')
    skip = _docstrings(tree)
    import_functions, import_modules = _import_names(tree)
    launch_modules, launch_functions = _launch_names(tree)
    scopes = {}

    def scope_of(node):
        chain = []
        current = parents.get(node)
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                chain.append(current)
            current = parents.get(current)
        scope = scopes.setdefault(id(tree), _Scope(tree))
        for owner in reversed(chain):
            key = id(owner)
            if key not in scopes:
                scopes[key] = _Scope(owner, scope)
            scope = scopes[key]
        return scope

    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    result = {'refs': set(), 'dynamic': [], 'launches': False, 'entry': False, 'commands': set(), 'entryUnknown': False,
              'entryCommands': set()}
    launching = set()
    refs = result['refs']
    for node in ast.walk(tree):
        refs.update(_node_refs(node, rel, module, is_package, skip, root_files))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            result['commands'] |= words(node.value, commands)
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if _import_call(node, import_functions, import_modules) and \
                    not _literal(_import_argument(node), scope_of(node)):
                result['dynamic'].append(node.lineno)
            if name in ENTRY_CALLS:
                result['launches'] = result['entry'] = True
                launching.add(node)
                command = node.args[0] if node.args else None
                if _string(command) is not None:
                    result['entryCommands'] |= {_string(command)} & commands
                elif isinstance(command, ast.JoinedStr) and command.values and _string(command.values[0]):
                    # f"extractor-{engine}": every command with that prefix.
                    result['entryCommands'] |= {c for c in commands if c.startswith(_string(command.values[0]))}
                elif not _passes_parameter(command, parents.get(node), parents):
                    result['entryUnknown'] = True
            elif name in LAUNCH_CALLS and (
                    isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in launch_modules
                    or isinstance(node.func, ast.Name) and node.func.id in launch_functions):
                result['launches'] = True
                if not (_detached(node) and isinstance(parents.get(node), ast.Expr)):
                    launching.add(node)
    # Paths and commands count as run only in a scope (a function, or the module's import-time
    # code) that starts a process: elsewhere a path is a record (a hook command it installs).
    executed, run_commands = set(), set()
    for scope in [tree] + [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]:
        own = list(_own_nodes(scope)) if scope is not tree else [n for n in _walk_outside_functions(tree) if n is not tree]
        if not any(isinstance(n, ast.Call) and n in launching for n in own):
            continue
        for n in own:
            executed |= _node_refs(n, rel, module, is_package, skip, root_files)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip:
                run_commands |= words(n.value, commands)
    result['executed'] = sorted(r for r in executed if '/' in r and r.split('/')[0] in ('entry', 'hooks', 'hermes_adapter', 'skills'))
    result['runCommands'] = run_commands | result['entryCommands']
    return result


def _attribute_chain(node):
    """`memvane.store.api.search` for an attribute chain rooted at a package name, or None."""
    names = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in TOPS and names:
        return '.'.join([node.id] + list(reversed(names)))
    return None


def _node_refs(node, rel, module, is_package, skip, root_files):
    """The refs one AST node holds by itself (not its children)."""
    refs = set()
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
    elif isinstance(node, ast.Attribute) and not isinstance(getattr(node, 'ctx', None), ast.Store):
        chain = _attribute_chain(node)
        if chain:
            refs.add(chain)
    elif isinstance(node, ast.Call):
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
    return refs


def _walk_outside_functions(tree):
    """The nodes of a module that run at import: everything but function bodies."""
    todo = [tree]
    while todo:
        node = todo.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                todo.append(child)


def target_refs(root, rel, function, root_files):
    """The refs that running `function` of module `rel` can reach: the module's import-time
    code, the function, and the module's own functions and classes it names, transitively."""
    try:
        with tokenize.open(str(root / rel)) as handle:
            tree = ast.parse(handle.read(), filename=rel)
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
        return None
    module = _module_name(rel)
    is_package = rel.endswith('__init__.py')
    skip = _docstrings(tree)
    defs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    if function not in defs:
        return None
    refs = set()
    for node in _walk_outside_functions(tree):
        refs |= _node_refs(node, rel, module, is_package, skip, root_files)
    seen, todo = set(), [function]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ast.walk(defs[name]):
            refs |= _node_refs(node, rel, module, is_package, skip, root_files)
            if isinstance(node, ast.Name) and node.id in defs and node.id not in seen:
                todo.append(node.id)
    return sorted(r for r in refs if _keep(r, root_files))


# A JavaScript import or require whose argument is not one plain string literal.
JS_DYNAMIC = re.compile(r"""(?<![\w.$])(?:import|require)\(\s*(?!(['"])[^'"\n]*\1\s*\)|`[^`$]*`\s*\))""")


def entry_targets(root):
    """`{command: "module:function"}` of the TARGETS table of entry/run.py, or {}."""
    path = root / 'entry' / 'run.py'
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'))
    except (OSError, SyntaxError, ValueError):
        return {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'TARGETS' for t in node.targets) \
                and isinstance(node.value, ast.Dict):
            table = {}
            for key, value in zip(node.value.keys, node.value.values):
                target = value.elts[0] if isinstance(value, ast.Tuple) and value.elts else value
                if _string(key) and _string(target):
                    table[_string(key)] = _string(target)
            return table
    return {}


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
    table = entry_targets(root)
    commands = frozenset(table)
    root_files = frozenset(p.name for p in root.iterdir() if p.is_file() and not p.is_symlink())
    targets = {}
    for command, target in table.items():
        module, _, function = target.partition(':')
        rel = module.replace('.', '/') + '.py'
        targets[command] = {'module': module, 'file': rel, 'refs': target_refs(root, rel, function, frozenset())}
    out = {'refs': {}, 'unparsed': [], 'dynamic': {}, 'launches': [], 'entry': [], 'commands': {},
           'entryUnknown': [], 'executed': {}, 'targets': targets}
    for rel, path in source_files(root):
        found = {'refs': set(), 'dynamic': [], 'launches': False, 'entry': False, 'commands': set(),
                 'entryUnknown': False}
        try:
            if path.suffix == '.py':
                # tokenize.open honours a PEP 263 coding declaration.
                with tokenize.open(str(path)) as handle:
                    found = python_refs(rel, handle.read(),
                                        frozenset() if rel.startswith('memvane/') else root_files, commands)
            else:
                text = strip_comments(rel, path.read_text(encoding='utf-8'))
                # In JavaScript and shell text `entry.` is a variable, not the entry package.
                found['refs'] = {r for r in text_refs(rel, text) | root_refs(text, root_files)
                                 if not r.startswith('entry.')}
                found['commands'] = words(text, commands)
                found['dynamic'] = [text.count('\n', 0, m.start()) + 1 for m in JS_DYNAMIC.finditer(text)]
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            out['unparsed'].append({'file': rel, 'error': type(exc).__name__})
            try:
                found['refs'] = text_refs(rel, path.read_text(encoding='utf-8', errors='replace'))
            except OSError:
                pass
        out['refs'][rel] = sorted(r for r in found['refs'] if _keep(r, root_files))
        if found['dynamic']:
            out['dynamic'][rel] = found['dynamic']
        if found['launches']:
            out['launches'].append(rel)
        if found['entry']:
            out['entry'].append(rel)
        if found.get('executed') or found.get('runCommands'):
            out['executed'][rel] = {'refs': found.get('executed', []), 'commands': sorted(found.get('runCommands', ()))}
        if found['commands']:
            out['commands'][rel] = sorted(found['commands'])
        if found['entryUnknown']:
            out['entryUnknown'].append(rel)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=str(ROOT))
    args = parser.parse_args(argv)
    json.dump(scan(Path(args.root).resolve()), sys.stdout, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
