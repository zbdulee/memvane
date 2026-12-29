"""Flag positional names that match a different parameter of a known function.

Resolve module-level functions through imported names, including a name another
module re-exports. Skip what this check cannot prove: methods, nested or decorated
functions, functions reached through a re-exported module, assigned aliases, star
imports, unpacked arguments, and calls inside a lambda, a default value, a
decorator or a class base.
"""

import ast
from collections import ChainMap
from importlib.util import resolve_name
from pathlib import Path


# (File, calling function, called function) -> reason.
ALLOWLIST = {
    ('memvane/install/project_cleanup_evidence.py', 'metadata_matches', 'persistent_node_equal'):
        'Both identities are dev/inode pairs and their inode comparison is symmetric.',
    ('memvane/learning/context_learning/global_selector_read.py', '_recent_cycles', 'effective_job_status'):
        'The selected row names the cycle status status and the job status job_status.',
    ('memvane/learning/context_learning/seam.py', '_store', 'record_fix_time'):
        'The marker goes in the learning root and is keyed by the project root.',
    ('memvane/learning/default_teacher_enable.py', 'restore', '_put'):
        'The old bytes are the replacement and the freshly read data is the CAS input.',
    ('memvane/sync/product_sync_worker.py', '_after_sync', 'drain_after_sync'):
        'The enriched route decision is named observed here, and grants are the observed input.',
    ('memvane/wiki/intake/wiki_compile_enqueue.py', 'compile_candidates', '_source_record'):
        'Both changed and deleted sources use the project root as their working directory.',
    ('memvane/wiki/lifecycle/census_progress.py', 'lifecycle_census', 'judge_cards'):
        'The remaining action window is the whole census subset, with no priority subset.',
}

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.ClassDef)


def product_modules():
    for directory in ('memvane', 'entry', 'hermes_adapter'):
        for path in sorted(Path(directory).rglob('*.py')):
            if {'tests', '_vendor'}.intersection(path.parts):
                continue
            parts = path.with_suffix('').parts
            module_parts = parts[:-1] if path.name == '__init__.py' else parts
            package_parts = parts[:-1]
            yield path, '.'.join(module_parts), '.'.join(package_parts)


def scope_nodes(scope):
    """Walk one scope, yielding nested definitions without entering their bodies."""
    pending = list(reversed(scope.body))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (*SCOPES, ast.Lambda)):
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


def imports(node, package):
    if isinstance(node, ast.ImportFrom):
        if node.level and not package:
            return
        module = resolve_name('.' * node.level + (node.module or ''), package)
        for alias in node.names:
            yield alias.asname or alias.name, f'{module}.{alias.name}'
    elif isinstance(node, ast.Import):
        for alias in node.names:
            head = alias.name.split('.')[0]
            yield alias.asname or head, alias.name if alias.asname else head


def parameter_names(args):
    positional = [arg.arg for arg in (*args.posonlyargs, *args.args)]
    return positional, {arg.arg for arg in args.kwonlyargs}


def local_names(scope, nodes, package, definitions=None):
    """A name bound in more than one way has no resolvable target."""
    if isinstance(scope, FUNCTIONS):
        positional, keyword_only = parameter_names(scope.args)
        names = dict.fromkeys([*positional, *keyword_only])
        names.update((arg.arg, None) for arg in (scope.args.vararg, scope.args.kwarg) if arg)
    else:
        names = {}
    for node in nodes:
        if isinstance(node, SCOPES):
            target = definitions.get(node) if definitions else None
            names[node.name] = target if names.get(node.name, target) == target else None
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names[node.id] = None
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names[node.name] = None
        for name, target in imports(node, package):
            names[name] = target if names.get(name, target) == target else None
    return names


def reference(expr, bindings):
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id)
    if isinstance(expr, ast.Attribute):
        parent = reference(expr.value, bindings)
        if parent:
            return f'{parent}.{expr.attr}'
    return None


def resolve_function(target, functions, aliases):
    seen = set()
    while target and target not in seen:
        if target in functions:
            return functions[target]
        seen.add(target)
        target = aliases.get(target)
    return None


def shifted_arguments(call, function):
    if function.decorator_list or any(isinstance(arg, ast.Starred) for arg in call.args):
        return []
    keywords = {keyword.arg for keyword in call.keywords}
    if None in keywords:
        return []
    positional, keyword_only = parameter_names(function.args)
    other_names = (set(positional) | keyword_only) - keywords
    return [(arg.id, param) for arg, param in zip(call.args, positional)
            if isinstance(arg, ast.Name) and arg.id != param and arg.id in other_names]


def scope_calls(scope, nodes, bindings, package, caller='<module>'):
    for node in nodes:
        if isinstance(node, SCOPES):
            child_nodes = list(scope_nodes(node))
            child_names = local_names(node, child_nodes, package)
            # A method sees the enclosing lexical bindings, outside the class namespace.
            parent = bindings.parents if isinstance(scope, ast.ClassDef) else bindings
            qualified = node.name if caller == '<module>' else f'{caller}.{node.name}'
            yield from scope_calls(node, child_nodes, parent.new_child(child_names), package, qualified)
        elif isinstance(node, ast.Call):
            yield caller, node, reference(node.func, bindings)


def load_module(path, module, package):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    nodes = list(scope_nodes(tree))
    definitions = {node: f'{module}.{node.name}' for node in tree.body if isinstance(node, FUNCTIONS)}
    names = local_names(tree, nodes, package, definitions)
    functions = {target: node for node, target in definitions.items() if names[node.name] == target}
    return tree, nodes, names, functions


def findings():
    functions, aliases, modules = {}, {}, []
    for path, module, package in product_modules():
        tree, nodes, names, definitions = load_module(path, module, package)
        functions.update(definitions)
        aliases.update((f'{module}.{name}', target) for name, target in names.items() if target)
        modules.append((path, package, tree, nodes, ChainMap(names)))
    for path, package, tree, nodes, bindings in modules:
        for caller, call, target in scope_calls(tree, nodes, bindings, package):
            function = resolve_function(target, functions, aliases)
            if function is None:
                continue
            shifts = shifted_arguments(call, function)
            if shifts:
                yield (path.as_posix(), caller, function.name), call.lineno, shifts


def main():
    unused = set(ALLOWLIST)
    status = 0
    for key, line, shifts in findings():
        if key in ALLOWLIST:
            unused.discard(key)
            continue
        path, caller, callee = key
        details = ', '.join(f'{name} -> {param}' for name, param in shifts)
        print(f'{path}:{line}: {caller} calls {callee} with shifted positional names ({details})')
        status = 1
    for path, caller, callee in sorted(unused):
        print(f'{path}: stale argument-name allowlist entry for {caller} -> {callee}')
        status = 1
    return status


if __name__ == '__main__':
    raise SystemExit(main())
