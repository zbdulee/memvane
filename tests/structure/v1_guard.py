#!/usr/bin/env python3
"""Import-free structural checks for the v1 domain boundaries."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import json
from pathlib import Path
import re
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import structure_guard as old_guard


def _top_statements(body):
    """Statements that bind module (or class) names, including inside top-level try/if blocks."""
    for node in body:
        if isinstance(node, ast.Try):
            for block in (node.body, node.orelse, node.finalbody, *[h.body for h in node.handlers]):
                yield from _top_statements(block)
        elif isinstance(node, ast.If):
            yield from _top_statements(node.body)
            yield from _top_statements(node.orelse)
        else:
            yield node


# Domains whose line ceiling is not 8,000 (tests/structure/README.md says why).
_DOMAIN_LINES = {'store': 8225, 'wiki/pipeline': 8850}


def _symbol_table(tree):
    result = set()
    for node in _top_statements(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            result.add(node.name)
        elif isinstance(node, ast.Import):
            result.update(a.asname or a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            result.update(a.asname or a.name for a in node.names if a.name != '*')
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                result.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return result


def _module_name(path):
    return old_guard.name_for(path)


def _import_targets(tree, path, names):
    """Resolve import statements, including delayed and relative imports."""
    module = _module_name(path)
    is_package = path.endswith('/__init__.py')
    for node in ast.walk(tree):
        candidates = []
        if isinstance(node, ast.Import):
            candidates = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                package = module.split('.') if is_package else module.split('.')[:-1]
                drop = node.level - 1
                package = package[:len(package) - drop] if drop <= len(package) else []
                base = '.'.join(package + ([base] if base else []))
            for item in node.names:
                child = base + '.' + item.name if base else item.name
                candidates.append(child if child in names else base)
        for candidate in set(candidates):
            parts = candidate.split('.')
            while parts and '.'.join(parts) not in names:
                parts.pop()
            target = names.get('.'.join(parts)) if parts else None
            if target:
                yield node.lineno, target


def _hook_closures(snapshot, trees):
    target = trees.get('entry/run.py')
    rows = {}
    if target:
        for node in target.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'TARGETS' for t in node.targets):
                try:
                    rows = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    pass
    names = {_module_name(path): path for path in trees}
    top = {}
    for src, dst, count in snapshot['graph']['top']:
        top.setdefault(src, set()).add(dst)
    result = {}
    for action in ('hook-classify', 'hook-serve'):
        row = rows.get(action)
        module = row[0].split(':', 1)[0] if isinstance(row, tuple) and len(row) == 3 else ''
        start = names.get(module)
        seen, todo = set(), [start] if start else []
        while todo:
            path = todo.pop()
            if path in seen:
                continue
            seen.add(path)
            todo.extend(top.get(path, ()))
        result[action] = sorted(seen)
    return result


def _test_paths(root, suffixes):
    """Test files: everything under test/ and tests/, and every memvane/**/tests/ folder."""
    found = set()
    for folder in ('test', 'tests', 'memvane'):
        base = root / folder
        if not base.is_dir():
            continue
        for file in base.rglob('*'):
            relative = file.relative_to(root)
            if (file.suffix in suffixes and '__pycache__' not in relative.parts and not file.is_symlink()
                    and (folder != 'memvane' or 'tests' in relative.parts[1:-1]) and file.is_file()):
                found.add(relative.as_posix())
    return sorted(found)


def _stdlib():
    stdlib_dir = Path(sysconfig.get_path('stdlib'))
    names = set(sys.builtin_module_names) | {p.stem for p in stdlib_dir.iterdir()
                                              if p.name not in ('site-packages', 'dist-packages') and
                                              (p.suffix == '.py' or (p.is_dir() and (p / '__init__.py').is_file()))}
    # C-extension stdlib modules (resource, fcntl, select, ...) live in lib-dynload.
    for base in {stdlib_dir, Path(sysconfig.get_path('platstdlib'))}:
        dynload = base / 'lib-dynload'
        if dynload.is_dir():
            names |= {p.name.split('.')[0] for p in dynload.iterdir() if p.suffix in ('.so', '.pyd')}
    return names


def _test_source(path):
    """The owner of a test file: a domain for memvane/<A>/tests, ``tests/<X>`` or ``test``."""
    parts = path.split('/')
    if parts[0] == 'memvane' and 'tests' in parts[1:-1]:
        return '/'.join(parts[1:parts.index('tests', 1)])
    if parts[0] == 'tests':
        return 'tests/' + parts[1] if len(parts) > 2 else 'tests'
    return 'test'


def _g8_targets(tree, aliases, names, wide):
    """Yield (line, target) for the patch calls of a test file.

    ``wide`` also reads ``mock.patch('...')`` and whole dotted memvane strings that
    name no module (patch target tables).
    """
    consumed = set()
    for node in ast.walk(tree):  # breadth first: a call comes before its argument
        if isinstance(node, ast.Call) and node.args:
            func, first = node.func, node.args[0]
            if isinstance(first, ast.Constant) and (
                    isinstance(func, ast.Name) and func.id == 'patch'
                    or wide and isinstance(func, ast.Attribute) and func.attr == 'patch'):
                consumed.add(id(first))
                yield node.lineno, first.value
            elif (isinstance(func, ast.Attribute) and func.attr == 'object' and len(node.args) > 1
                  and isinstance(first, ast.Name) and isinstance(node.args[1], ast.Constant)):
                module = aliases.get(first.id)
                if module:
                    yield node.lineno, module + '.' + str(node.args[1].value)
        elif (wide and isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in consumed
              and _DOTTED_NAME.fullmatch(node.value) and node.value not in names):
            yield node.lineno, node.value


def _patch_checks(root, trees, paths):
    names = {_module_name(path): path for path in trees}
    known_modules = set(names) | {_module_name(path) for path in paths}
    symbols = {path: _symbol_table(tree) | {'__file__', '__name__', '__package__'} for path, tree in trees.items()}
    bad, unknown = [], []
    for relative in paths:
        path = root / relative
        try:
            tree = ast.parse(path.read_text(encoding='utf8'), filename=str(path))
        except (OSError, SyntaxError, UnicodeError):
            continue
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    aliases[item.asname or item.name.split('.')[0]] = item.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                for item in node.names:
                    aliases[item.asname or item.name] = node.module + '.' + item.name
        # Outside the old test/ tree G8 also reads mock.patch('...') and whole dotted
        # memvane strings (patch target tables); test/ keeps its S4 reading.
        for lineno, target in _g8_targets(tree, aliases, known_modules, not relative.startswith('test/')):
            if not isinstance(target, str) or '.' not in target:
                continue
            parts = target.split('.')
            location = relative + ':' + str(lineno)
            module_path, remaining = None, []
            for index in range(len(parts) - 1, 0, -1):
                candidate = '.'.join(parts[:index])
                if candidate in names:
                    module_path, remaining = names[candidate], parts[index:]
                    break
            if module_path is None:
                if target.startswith('memvane.'):
                    bad.append(location + ':' + target + ':missing_module')
                else:
                    unknown.append(location + ':' + target)
                continue
            if remaining[0] not in symbols[module_path]:
                bad.append(location + ':' + target + ':missing_attribute')
                continue
            current = trees[module_path]
            for attr in remaining:
                definition = next((n for n in current.body if isinstance(n, ast.ClassDef) and n.name == attr), None)
                if definition is None:
                    break  # Imported objects and instances cannot be resolved statically here.
                current = definition
            else:
                continue
            if isinstance(current, ast.ClassDef) and attr not in _symbol_table(current):
                bad.append(location + ':' + target + ':missing_attribute')
    return sorted(set(bad)), sorted(set(unknown))


# Test G1 (S5): what a test may name. memvane/<A>/tests/** names memvane.<A>.*,
# memvane.kernel.*, tests.support.* and the api/types of other domains;
# tests/<X>/** names api/types, kernel, tests.support.* and its own folder. Import
# statements, literal import_module/__import__ arguments, patch targets and Python
# embedded in string literals (``-c`` scripts, the Python inside .mjs files) all
# count. A '_' name of another domain's api is a finding as well.
#
# tests/structure holds the guard itself; its .mjs self-tests carry synthetic
# sources that name internal modules on purpose.
_TEST_G1_EXEMPT_DIRS = ('tests/structure/',)
# Each entry: (test file, dotted name it may name) -> reason. An entry whose file
# exists but never names it is itself a finding (unused_exception).
_TEST_G1_EXCEPTIONS = {
    ('tests/e2e/handoff_four_processes.py', 'memvane.runtime.runtime_work'): 'two-bundle timer and worker handoff boundary',
    ('tests/e2e/handoff_four_processes.py', 'memvane.runtime.host_bundle'): 'synthetic installed bundle inventory',
    ('tests/e2e/handoff_four_processes.py', 'memvane.runtime.runtime_monitor'): 'two-bundle monitor handoff boundary',
    ('tests/e2e/handoff_four_processes.py', 'memvane.resident.resident_service'): 'two-bundle resident handoff boundary',
    ('tests/e2e/handoff_four_processes.py', 'memvane.resident.tests.support'): 'model-free owned worker fixture',
    ('memvane/resident/tests/model/resident_embed_smoke.py', 'memvane.provider.runtime_digests'): 'prevent live digest-cache writes during real-model smoke',
    ('tests/e2e/checkout_cache_e2e.py', 'memvane.store.checkout.checkout_view'): 'records sealed under another boot device number',
    ('tests/e2e/checkout_cache_e2e.py', 'memvane.sync.product_sync_worker'): 'fixture pass budget for comparing git probe counts',
    ('tests/support/source_receipts.py', 'memvane.store.checkout.checkout_values'): 'lift the checkout capture budget so a slow host settles each receipt job',
    ('tests/support/source_receipts.py', 'memvane.store.checkout.checkout_view'): 'lift the per-Git checkout budget so a slow host settles each receipt job',
    ('tests/e2e/sync_profile_scale.py', 'memvane.store.tests.support'): 'synthetic row store fixture',
    ('tests/e2e/sync_profile_scale.py', 'memvane.sync.product_sync_worker'): 'measured sync fill path',
    # The full-size wiki receipt run loads the large classes the domain suites skip.
    ('tests/e2e/wiki_receipt_scale.py', 'memvane.wiki.compile.tests.integration.test_discovery_grant_scale'): 'full-size grant contracts',
    ('tests/e2e/wiki_receipt_scale.py', 'memvane.wiki.compile.tests.receipts.test_excluded_target_settlement'): 'full-size U01 contract',
    ('tests/e2e/wiki_receipt_scale.py', 'memvane.wiki.compile.tests.receipts.test_release_source_receipts'): 'full-size U02 contract',
    ('tests/e2e/wiki_receipt_scale.py', 'memvane.wiki.pipeline.tests.integration.test_source_retention_scale'): 'full-size T51 contract',
    # The 1.x -> 2.0 migration test feeds rows that a release tag's own writers produced.
    ('memvane/wiki/pipeline/tests/tagged_v1_ledgers.py', 'memvane.wiki.compile.wiki_compile'): 'release-tag manifest writer',
    ('memvane/wiki/pipeline/tests/tagged_v1_ledgers.py', 'memvane.wiki.dedup.wiki_dedup_resolve'): 'release-tag dedup-skipped writer',
    ('memvane/wiki/pipeline/tests/tagged_v1_ledgers.py', 'memvane.wiki.verify.wiki_verify_worker'): 'release-tag verify-skipped writer',
    ('memvane/wiki/verify/tests/integration/test_automatic_recheck.py', 'memvane.wiki.dedup.wiki_dedup_resolve'): 'real keeper and loser writer before automatic review claim',
    ('memvane/wiki/verify/tests/integration/test_automatic_recheck.py', 'memvane.wiki.pipeline.publish.rename_noreplace'): 'interrupt a first card before or after its atomic rename',
    ('memvane/wiki/verify/tests/integration/test_automatic_recheck.py', 'memvane.wiki.pipeline.publish._write_temp'): 'interrupt discard preparation before creating the temporary image',
    ('memvane/wiki/verify/tests/integration/test_automatic_recheck.py', 'memvane.wiki.pipeline.publish._exchange'): 'interrupt pass publication on either side of the real exchange',
    ('memvane/wiki/verify/tests/integration/test_automatic_recheck.py', 'memvane.sync.product_sync_worker'): 'compare sync wake offers with verify ownership and receipts',
    ('memvane/wiki/verify/tests/integration/test_retroactive_recheck.py', 'memvane.sync.product_sync_worker'): 'count sync wake offers while the Git policy is unreadable',
    ('memvane/wiki/verify/tests/integration/test_retroactive_recheck.py', 'memvane.wiki.compile.selected_execution'): 'count compile rewakes while the Git policy is unreadable',
    ('memvane/wiki/compile/tests/receipts/test_superseded_revision.py', 'memvane.sync.product_sync_worker'): 'count sync wake offers for supersession that waits for a held review',
    # Receipt fixtures come from the real compile worker and extraction job (no hand-made rows).
    ('tests/support/source_receipts.py', 'memvane.wiki.compile.job_extraction'): 'real source extraction receipt writer',
    ('tests/support/source_receipts.py', 'memvane.wiki.compile.wiki_compile_worker'): 'real compile worker drives the receipt writer',
    # The learning wake's transition table drives the queue and the dispatcher that own the row.
    ('memvane/learning/tests/statemachine/test_m09_wake.py', 'memvane.runtime.runtime_work'): 'the wake row writers of the learning kind',
    ('memvane/learning/tests/statemachine/test_m09_wake.py', 'memvane.runtime.runtime_wake_policy'): 'the retry cap of the learning kind',
    # Recovery integration spans the selector writer, queue owner, and deployed lifecycle handlers.
    ('memvane/learning/tests/integration/global_admission_fixture.py', 'memvane.runtime.runtime_work'): 'drain the real revision-scoped selector wake with a virtual clock',
    ('memvane/learning/tests/globalrecovery/test_global_admission_apply_1117.py', 'memvane.runtime.runtime_work'): 'timer and worker lease validation after interruption',
    ('memvane/learning/tests/globalrecovery/test_global_admission_apply_1117.py', 'memvane.app.entry_commands'): 'application lifecycle arms the existing wake timer',
    ('memvane/learning/tests/globalwake/test_global_admission_handoff_1117.py', 'memvane.runtime.runtime_work'): 'real dispatch preflight uses virtual samples before computing',
    ('memvane/learning/tests/globalwake/test_global_admission_ledger_1117.py', 'memvane.runtime.runtime_work'): 'durable wake capacity, promotion and settlement',
    ('memvane/learning/tests/globalwake/test_global_admission_resync_1117.py', 'memvane.runtime.runtime_work'): 'the real timer loop, a full queue and the v1.1.16 delayed wake meet the periodic check',
    ('memvane/learning/tests/globalrecovery/test_global_admission_recovery_1117.py', 'memvane.runtime.runtime_work'): 'reconcile and settle the running revision in its actual transaction',
    ('memvane/learning/tests/project/test_project_admission_1117.py', 'memvane.runtime.runtime_work'): 'real project wake dispatch and retry timing under a virtual clock',
    ('memvane/learning/tests/project/test_project_admission_1117.py', 'memvane.app.wiring'): 'the app must propagate project preflight instead of acknowledging the wake',
    ('memvane/learning/tests/globalrecovery/test_global_selector_cursor_1118.py', 'memvane.runtime.runtime_work'): 'interrupt the real dispatcher before and after its revision-scoped acknowledgement and simulate its reboot lease',
    ('memvane/learning/tests/globalrecovery/test_global_selector_cursor_1118.py', 'memvane.runtime.resource_coordination'): 'bind the guard to the isolated coordinator or create the released trainer reservation',
    ('memvane/learning/tests/globalwake/test_global_selector_schedule_1118.py', 'memvane.app.wiring'): 'observe the real project dispatch result before wake acknowledgement',
    ('memvane/learning/tests/globalwake/test_global_selector_schedule_1118.py', 'memvane.runtime.runtime_work'): 'interrupt the actual queue claim, occupancy and revision-scoped settlement',
    ('memvane/learning/tests/integration/test_learning_runtime_resources.py', 'memvane.runtime.resource_coordination'): 'use the real training guard in the isolated fixture root',
    ('memvane/learning/tests/history/test_selector_historical_world_1118.py', 'memvane.ui.project_settings._write_settings_atomic'): 'publish the actual UI opt-out and reapproval settings file under its writer lock',
    ('memvane/learning/tests/history/test_selector_historical_world_1118.py', 'memvane.ui.runtime_adapters.learning_view'): 'assert the real dashboard DTO for a renewal refused for reapproval',
    ('memvane/learning/tests/scenario/test_selector_optimizer_boundary_1118.py', 'memvane.runtime.runtime_work'): 'hold a real pending or running indexing wake across the optimizer group boundary',
    ('memvane/learning/tests/scenario/test_selector_optimizer_boundary_1118.py', 'memvane.runtime.resource_coordination'): 'create the prior release’s positive reservation and check its inventory admission',
    # The A matrix judges each caller at its own product boundary; the learning callers reuse its latch cells.
    ('memvane/runtime/tests/integration/test_admission_matrix_1117.py', 'memvane.resident.resident_service'): 'resident cold start through Service._load_attested and its installed admit callback',
    ('memvane/runtime/tests/integration/test_admission_matrix_1117.py', 'memvane.resident.tests.support'): 'synthetic resident provider manifest',
    ('memvane/runtime/tests/integration/test_admission_matrix_1117.py', 'memvane.recall.selected_recall'): 'recall vector source admission and its keyword provider fallback',
    ('memvane/runtime/tests/integration/test_admission_matrix_1117.py', 'memvane.recall.recall_scope'): 'count the sync and provider wakes a refused recall sends',
    ('memvane/learning/tests/project/test_admission_matrix_learning_1117.py', 'memvane.runtime.tests.integration.test_admission_matrix_1117'): 'the shared A-matrix latch cells written by both writers',
    ('memvane/learning/tests/project/test_project_admission_1117.py', 'memvane.runtime.tests.integration.test_admission_matrix_1117'): 'the 1.1.16 latch writer of the A matrix',
    # The hook and resident lifecycles read the Selector's durable obligation that its own writer leaves.
    ('memvane/host/tests/integration/test_start_owner_recovery_1117.py', 'memvane.learning.context_learning'): 'Selector schedule writer and the hook-side recovery hint',
    ('memvane/host/tests/integration/test_start_owner_recovery_1117.py', 'memvane.learning'): 'the learning modules a hook start may load',
    ('memvane/resident/tests/integration/test_tick_selector_recovery_1117.py', 'memvane.learning.context_learning'): 'Selector schedule writer for the resident tick',
    ('memvane/resident/tests/integration/test_admission_recovery.py', 'memvane.recall.selected_recall'): 'query and cold launch share the coordinator with independent live samples',
    # LP-1 drives middle edits through the real in-process posttool hook capture slot after cold run-hook checks.
    ('memvane/learning/tests/lp1.py', 'memvane.host.host_response'): 'posttool hook capture slot boundary',
    # Reattestation E2E drives the real resident with a model-free socket worker.
    ('memvane/provider/tests/integration/reattest_hook_e2e.py', 'memvane.resident.resident_service'): 'resident adoption boundary',
    ('memvane/provider/tests/integration/reattest_hook_e2e.py', 'memvane.resident.tests.support'): 'synthetic resident worker',
    # Host entry tests exercise the real entry/adapter boundary in process.
    ('memvane/diagnostics/tests/integration/test_compile_worker_diagnostics.py', 'entry.run'): 'compile entry diagnostics boundary',
    ('memvane/diagnostics/tests/integration/test_dispatch_worker_diagnostics.py', 'entry.run'): 'dispatch entry diagnostics boundary',
    ('memvane/diagnostics/tests/integration/test_hermes_diagnostics.py', 'hermes_adapter.core_bridge.recall_context'): 'Hermes adapter diagnostics boundary',
    ('memvane/diagnostics/tests/integration/test_recall_retry_event.py', 'entry.run'): 'recall entry retry event boundary',
    ('memvane/ui/tests/integration/test_overview.py', 'entry.run'): 'compile worker to dashboard warning boundary',
    ('memvane/sync/tests/integration/test_schema3_sync_publish.py', 'memvane.store.view.view_store'): 'interrupt real stage transactions before the first and after the last page',
    ('memvane/sync/tests/integration/test_schema3_sync_publish.py', 'memvane.store.view.view_rows._PAGE'): 'exercise multiple stage pages under the bounded raw scan',
    ('memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py', 'memvane.wiki.intake.wiki_discovery'): 'bound free discovery pages while the compile worker consumes real batches',
    ('memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py', 'memvane.ui.project_settings'): 'apply and count the real dashboard write before the first upgraded sync',
    ('memvane/sync/tests/integration/test_skip_freshness.py', 'memvane.ui.wiki_adapters._publication_usage'): 'dashboard counts over the actual bounded publication',
    ('memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py', 'memvane.wiki.intake.wiki_discovery'): 'real discovery proofs for release and interrupted sync fixtures',
    ('memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py', 'memvane.wiki.intake.wiki_compile_enqueue.enqueue_payload'): 'isolated v1.1.16 writer with explicit selected or pending-only input',
    ('memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py', 'memvane.sync.compile_intents'): 'stop acknowledgement after the real compile intent publishes',
    ('memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py', 'memvane.wiki.lifecycle.wiki_lifecycle._recently_refreshed'): 'exercise target reentry while lifecycle cooldown holds',
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'entry.run'): 'dedup writer to age pruning boundary',
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'memvane.app.runtime_dispatch'): 'project the actual capacity writer deadline onto the dispatch result',
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'memvane.runtime.runtime_wake_policy'): 'prove the persisted writer deadline does not count as a failed wake',
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'memvane.wiki.intake.wiki_backfill'): 'check the persisted backfill cohort and its completion summary',
    ('memvane/wiki/compile/tests/cells/test_compile_loop_110.py', 'memvane.app.runtime_dispatch'): 'feed the selected compile report into the real wake owner',
    ('memvane/wiki/compile/tests/cells/test_compile_loop_110.py', 'memvane.runtime.runtime_work'): 'persist and reopen the wake across managed-directory refusal',
    ('memvane/wiki/compile/tests/cells/test_compile_loop_110.py', 'memvane.wiki.verify.review_queue'): 're-inventory the released verdict without editing the persisted plan',
    # 1.0.19 selector budget: the real hook entry drives recall into the learning
    # selector and a model-free in-process inference service.
    ('memvane/host/tests/integration/test_selector_budget_119.py', 'memvane.learning.context_learning'): 'selector client and inference service boundary',
    ('memvane/host/tests/integration/test_selector_budget_119.py', 'memvane.learning.tests.unit'): 'model-free tokenizer and table model fixture',
    ('memvane/host/tests/integration/test_selector_budget_119.py', 'memvane.recall.verified_rows'): 'selector lane budget and measure table',
    ('memvane/learning/tests/integration/test_adapter_update_119.py', 'memvane.recall.verified_rows'): 'recall answer before renewal',
    # 1.0.19 setup entry: a real host inventory timeout reaches the setup command.
    ('memvane/app/tests/unit/test_setup_entry_inventory_119.py', 'memvane.learning.context_learning'): 'host inventory timeout and deferral boundary',
    # Machine-local learning settings: both strip commands share one write boundary and result.
    ('memvane/learning/tests/project/test_local_learning_settings.py', 'memvane.app.setup_entry'): 'setup strip command result',
    # The dashboard's settings writer lands between a stopped renewal and its next pass.
    ('memvane/learning/tests/project/test_local_learning_settings.py', 'memvane.ui.project_settings'): 'dashboard settings writer',
    ('memvane/learning/tests/project/test_local_learning_settings.py', 'memvane.ui.read_adapters'): 'dashboard target resolution stand-in',
    # Onboarding E2E injects interruption at durable write and transition boundaries.
    ('tests/e2e/onboarding_fixture.py', 'memvane.host.route_input.main'): 'hook classification entry',
    ('tests/e2e/onboarding_fixture.py', 'memvane.host.host_response.main'): 'hook response entry',
    ('tests/e2e/onboarding_fixture.py', 'memvane.install.initial_build'): 'build pointer interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.install.ledger_common'): 'ledger interruption evidence',
    ('tests/e2e/onboarding_fixture.py', 'memvane.install.application.onboarding_activation'): 'activation write interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.install.application.onboarding_workflow'): 'prepare and build interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.install.application.onboarding_restore'): 'restore interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.journal.journal_reader'): 'reader transition interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.journal.install_journal'): 'journal transaction interruption',
    ('tests/e2e/onboarding_fixture.py', 'memvane.app.setup_entry'): 'setup CLI dispatch',
    ('tests/e2e/onboarding_fixture.py', 'memvane.host.onboarding_notice'): 'onboarding notice state',
    # Provenance E2E exercises worker entry and a real stamp failure boundary.
    ('tests/e2e/wiki_db_provenance.py', 'memvane.wiki.compile.wiki_compile_worker'): 'compile fingerprint producer',
    ('tests/e2e/wiki_db_provenance.py', 'memvane.wiki.verify.wiki_verify_worker'): 'verify worker and stamp fault',
    # Age-prune state table: real writer cards, the prune's clock moved forward, faults in the delete.
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'memvane.wiki.lifecycle.wiki_source_retire'): 'byte change and kill right before a delete',
    ('memvane/wiki/compile/tests/cells/test_age_prune.py', 'memvane.wiki.lifecycle.wiki_prune'): 'enable the disabled age writer only in its integration fixture',
    ('memvane/wiki/compile/tests/cells/test_wiki_ledger_history.py', 'memvane.wiki.pipeline.image_history'): 'interrupt conversion inside its page transaction',
    ('memvane/wiki/compile/tests/cells/test_wiki_ledger_history.py', 'memvane.wiki.pipeline.publish'): 'interrupt card publish between file exchange and ledger settlement',
    ('memvane/wiki/compile/tests/cells/test_wiki_ledger_history.py', 'memvane.wiki.engines.execution._InvocationReason'): 'inject verified no-charge evidence at the provider return boundary',
    ('memvane/wiki/compile/tests/cells/test_wiki_ledger_history.py', 'memvane.wiki.dedup.wiki_dedup_resolve._publish_keeper'): 'seed an image through the keeper writer before settling the pair',
    ('memvane/wiki/compile/tests/cells/test_wiki_ledger_history.py', 'memvane.wiki.lifecycle.wiki_source_retire.record_source_revisions'): 'seed a transition through the lifecycle revision writer',
    ('memvane/wiki/compile/tests/integration/test_review_settlement_causes.py', 'memvane.wiki.pipeline.review_recovery.now_iso'): 'fail between a settled reason and its audit row',
    # Archived writer subprocesses stop inside real publication and verify transactions.
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.pipeline.decisions.DecisionLedgerMixin'): 'stop after a returned provider error is recorded',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.pipeline.verify_queue.VerifyQueueMixin'): 'stop before and after a review job closes',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.engines.execution._InvocationReason'): 'supply the released adapter refund evidence',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.pipeline.discard_exchange.DiscardExchangeMixin'): 'stop before and after discard settlement',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.pipeline.publish'): 'stop at temp fsync, rename and temp cleanup',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.pipeline.store.PipelineStore'): 'stop before the publish transaction starts',
    ('memvane/wiki/compile/tests/tagged_image_history.py', 'memvane.wiki.verify.wiki_verify_worker'): 'stop at the claim, verdict and verified-image boundaries',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.compile.backfill_work.time'): 'advance only the writer retry clock',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.compile.tests.release_tags'): 'extract the released writer once per directory',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.compile.ledger_upgrade'): 'run cutover between retirement and recovery',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.compile.wiki_compile'): 'publish a card through the compile child writer',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.compile.wiki_compile_worker'): 'run the source queue with an isolated compile child',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.engines.execution._InvocationReason'): 'supply the released adapter refund evidence',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.pipeline.publish'): 'stop before temp creation and advance the orphan cleanup clock',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.pipeline.retention.RetentionMixin'): 'stop after committing exactly one mature trash receipt',
    ('memvane/wiki/lifecycle/tests/integration/test_wiki_ledger_lifecycle.py', 'memvane.wiki.pipeline.store.PipelineStore'): 'stop after temp fsync before the publish transaction starts',
    # Wiki pipeline E2E: the worker entry in process, a kill inside the card exchange, Hermes hooks.
    ('tests/e2e/wiki_pipeline_e2e.py', 'memvane.wiki.compile.wiki_compile_worker'): 'compile worker entry',
    ('tests/e2e/wiki_pipeline_e2e.py', 'memvane.wiki.pipeline.publish'): 'worker killed inside the card exchange',
    ('tests/e2e/wiki_pipeline_e2e.py', 'hermes_adapter.core_bridge'): 'Hermes plugin hooks in a child',
}
_EMBEDDED_FROM = re.compile(r'\bfrom[ \t]+([A-Za-z_][\w.]*)[ \t]+import[ \t]*(?:\(([^)]*)\)|([\w \t,]+))')
_EMBEDDED_IMPORT = re.compile(r'(?<![\w.])import[ \t]+([A-Za-z_][\w.]*(?:[ \t]+as[ \t]+\w+)?'
                              r'(?:[ \t]*,[ \t]*[A-Za-z_][\w.]*(?:[ \t]+as[ \t]+\w+)?)*)')
_EMBEDDED_CALL = re.compile(r'\b(import_module|__import__|patch)\(\s*\\?[\'"]([A-Za-z_][\w.]*)\\?[\'"]')
# A whole string that is a dotted memvane name: a patch target kept in a table.
_DOTTED_NAME = re.compile(r'memvane(?:\.\w+)+')
_QUOTED_NAME = re.compile(r'[\'"`](memvane(?:\.\w+)+)[\'"`]')


def _embedded_references(text):
    """Yield (offset, kind, dotted) for Python import and patch text inside a string."""
    for match in _EMBEDDED_FROM.finditer(text):
        base = match.group(1)
        if base == '__future__':
            continue
        for item in (match.group(2) or match.group(3) or '').split(','):
            words = item.split()
            if words and words[0] != '*':
                yield match.start(), 'embedded', base + '.' + words[0]
    for match in _EMBEDDED_IMPORT.finditer(text):
        for item in match.group(1).split(','):
            yield match.start(), 'embedded', item.split()[0]
    for match in _EMBEDDED_CALL.finditer(text):
        yield match.start(), 'embedded_patch' if match.group(1) == 'patch' else 'embedded', match.group(2)


def _python_references(tree, module, is_package):
    """Yield (line, kind, dotted) for the names a Python test file reaches."""
    aliases = {}
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split('.')[0]] = item.asname and item.name or item.name.split('.')[0]
                yield node.lineno, 'import', item.name
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_from(node, module, is_package)
            if base == '__future__':
                continue
            for item in node.names:
                if item.name != '*':
                    aliases[item.asname or item.name] = base + '.' + item.name
                yield node.lineno, 'import', base if item.name == '*' else base + '.' + item.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            for offset, kind, dotted in _embedded_references(node.value):
                yield node.lineno + node.value.count('\n', 0, offset), kind, dotted
            if _DOTTED_NAME.fullmatch(node.value):
                yield node.lineno, 'string', node.value
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func, first = node.func, node.args[0]
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ''
        if name in ('import_module', '__import__') and isinstance(first, ast.Constant) \
                and isinstance(first.value, str) and not first.value.startswith('.'):
            yield node.lineno, 'import_module', first.value
        elif name == 'patch' and isinstance(first, ast.Constant) and isinstance(first.value, str):
            yield node.lineno, 'patch', first.value
        elif (name == 'object' and isinstance(func.value, ast.Name) and func.value.id == 'patch'
              and isinstance(first, ast.Name) and first.id in aliases and len(node.args) > 1
              and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
            yield node.lineno, 'patch', aliases[first.id] + '.' + node.args[1].value


def _test_reference(dotted, source, names, contexts, symbols):
    """None when a test owned by ``source`` may name ``dotted``; otherwise the reason."""
    parts = dotted.split('.')
    if parts[0] == 'tests':
        owner = 'tests/' + parts[1] if len(parts) > 1 else 'tests'
        return None if owner in ('tests/support', source) else 'test_module'
    if parts[0] == 'memvane' and 'tests' in parts[1:]:
        return None if '/'.join(parts[1:parts.index('tests', 1)]) == source else 'test_module'
    for index in range(len(parts), 0, -1):
        path = names.get('.'.join(parts[:index]))
        if path is None:
            continue
        rest = parts[index:]
        if path.endswith('__init__.py') and rest and rest[0] not in symbols[path]:
            break  # memvane.<gone>: a package prefix whose next name is neither a module nor bound in it.
        owner = contexts[path]
        if owner == 'kernel' or owner == source:
            return None
        if not path.endswith(('/api.py', '/types.py')):
            return 'internal'
        return 'private_api' if rest and _private(rest[0]) else None
    return 'missing_module' if parts[0] == 'memvane' else None


def test_checks(root, trees, contexts):
    """Return (G8 findings, unresolved patch targets, test G1 findings) for the test files under root."""
    bad, unknown = _patch_checks(root, trees, _test_paths(root, ('.py',)))
    names = {_module_name(path): path for path in trees}
    symbols = {path: _symbol_table(tree) for path, tree in trees.items() if path.endswith('__init__.py')}
    findings, used, present = [], set(), set()
    for relative in _test_paths(root, ('.py', '.mjs')):
        if relative.startswith('test/') or relative.startswith(_TEST_G1_EXEMPT_DIRS):
            continue
        present.add(relative)
        source = _test_source(relative)
        try:
            text = (root / relative).read_text(encoding='utf8')
        except (OSError, UnicodeError):
            continue
        if relative.endswith('.py'):
            try:
                tree = ast.parse(text, filename=relative)
            except SyntaxError:
                findings.append(f'{relative}:0:parse:-:syntax_error')
                continue
            references = _python_references(tree, _module_name(relative), relative.endswith('/__init__.py'))
        else:
            quoted = ((m.start(), 'string', m.group(1)) for m in _QUOTED_NAME.finditer(text))
            references = ((text.count('\n', 0, offset) + 1, kind, dotted)
                          for offset, kind, dotted in list(_embedded_references(text)) + list(quoted))
        seen = set()
        for line, kind, dotted in references:
            # One site per (line, name): a patch('memvane.x') call is also a dotted string.
            if (line, dotted) in seen:
                continue
            seen.add((line, dotted))
            reason = _test_reference(dotted, source, names, contexts, symbols)
            if reason is None:
                continue
            key = next((k for k in _TEST_G1_EXCEPTIONS
                        if k[0] == relative and (dotted == k[1] or dotted.startswith(k[1] + '.'))), None)
            if key:
                used.add(key)
                continue
            findings.append(f'{relative}:{line}:{kind}:{dotted}:{reason}')
    for path, dotted in sorted(set(_TEST_G1_EXCEPTIONS) - used):
        if path in present:
            findings.append(f'{path}:0:exception:{dotted}:unused_exception')
    by_line = lambda line: (line.split(':', 1)[0], int(line.split(':', 2)[1]), line)
    return bad, unknown, sorted(set(findings), key=by_line)


# Strict rules (S4b): api passages that the import-path checks of G1/G5 do not see,
# and SQL that names a table owned by another domain. Reported separately until the
# product reaches zero; `--strict` folds them into the exit status.

_TUPLE_ATTRS = {'_replace', '_asdict', '_fields', '_make', '_field_defaults'}
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_API_PARTS = ('api', 'types')
# api.py name limit: 30, journal excepted at its exact count. journal owns both
# selection/reader proofs and initial-build/writer records; no other domain uses
# only the build/writer half, the halves import each other (selection -> build
# lookup/record in route_selection, install_journal x2, dispatch_target; build ->
# install_journal and journal_reader in initial_build, writer_scope), and the
# selection half alone needs 41 names, so splitting would not meet the limit.
# runtime excepted at its exact count: every name is one distinct implementation
# function with another domain's caller (learning alone uses 30 of them: the
# admission, provider, CPU-share, coordination and calibration primitives of the
# trainer and inference service, plus load/sha behind the calibration adapter
# that scripts/development_guard.py imports; wake queue/sync owner serve host,
# app, sync, wiki, journal and install; the QA ledger trio serves the wiki CLI).
# The background-bundle handle also serves resident and app handoff. No two
# names forward to the same callee, so no merge keeps behavior.
# wiki/workspace excepted at its exact count: 31 functions, each one distinct
# workspace implementation (card/run/mutation locks, queue paths, claims and job
# timestamps, lifecycle requests, the selected-route proof and checkout, scan
# cursors, atomic writes, the declared wiki collection, the activity log) with a caller in wiki/compile, wiki/verify,
# wiki/dedup, wiki/intake, wiki/lifecycle, host, sync or app; no two share a
# callee.
# wiki/card excepted at its exact count: 48 functions, each forwarding to a
# distinct card implementation (frontmatter parsing and field rendering, body
# parsing, YAML scalar
# dump/load, recall trust, declared sources, source freshness and pending
# refreshes, source spans) and each called from wiki/compile, wiki/verify,
# wiki/lifecycle, wiki/dedup, wiki/intake, store, sync, host or learning. Card is the stored
# card contract every wiki writer and reader shares; no two names share a callee.
# settings excepted at its exact count: 31 functions, each forwarding to a
# distinct config, path or lock implementation; the 31st, safe_learning_root,
# is the file-system test of a learning namespace that the settings reader's
# local-learning precedence and the learning workers (shared_root._safe_root,
# activation, strip) must share, and types.py cannot hold I/O.
# SkipPaths and its six methods are the source-policy port. for_generation
# replaces its existing flat wrapper. Validation, policy construction,
# physical spelling, upgrade comparison, and diagnostics share this port.
_API_NAME_LIMITS = {'journal': 51, 'runtime': 42, 'wiki/workspace': 31, 'wiki/card': 48, 'settings': 36}
_CREATE_TABLE = re.compile(r'\bCREATE\s+(?:TEMP(?:ORARY)?\s+|VIRTUAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?'
                           r'(?!IF\b)["`\[]?(?:\w+\.)?(\w+)', re.I)
_TABLE_USE = re.compile(r'\b(DELETE\s+FROM|FROM|INTO|UPDATE|JOIN)\s+["`\[]?(?:main\.)?(\w+)')
# Resource handles (S4b rule 2): an object holding a connection or lock may cross
# the boundary when its owner declares the public members in types.py as a
# typing.Protocol. Each api function below hands out such a handle: its result
# (a str value) or the listed positions of the tuple it yields. Members of a
# handle outside the Protocol are findings; '_' members stay findings. Each
# Protocol names the class whose method signatures it must repeat.
_HANDLE_SOURCES = {
    'memvane.store.api.open_store': 'memvane.store.types.ViewStoreHandle',
    'memvane.journal.api.build_writer_scope': 'memvane.journal.types.WriterHandle',
    'memvane.journal.api.selected_v1_writer_scope': 'memvane.journal.types.WriterHandle',
    'memvane.journal.api.pin_schema3': ('memvane.store.types.ViewStoreHandle', None, None),
    'memvane.runtime.api.coordinator': 'memvane.runtime.types.CoordinatorHandle',
    'memvane.runtime.api.wake_queue': 'memvane.runtime.types.WakeQueueHandle',
    'memvane.runtime.api.supervisor': 'memvane.runtime.types.SupervisorHandle',
    'memvane.runtime.api.training_guard': 'memvane.runtime.types.TrainingGuardHandle',
    'memvane.provider.api.reviewed_provider': 'memvane.provider.types.ReviewedProviderHandle',
    'memvane.wiki.pipeline.api.open_pipeline': 'memvane.wiki.pipeline.types.PipelineHandle',
}
_HANDLE_CLASSES = {
    'memvane.store.types.ViewStoreHandle': 'memvane.store.view.view_store.ViewStore',
    'memvane.journal.types.WriterHandle': 'memvane.journal.types.WriterToken',
    'memvane.runtime.types.CoordinatorHandle': 'memvane.runtime.resource_coordination.Coordinator',
    'memvane.runtime.types.WakeQueueHandle': 'memvane.runtime.runtime_work.WakeQueue',
    'memvane.runtime.types.SupervisorHandle': 'memvane.runtime.runtime_monitor.Supervisor',
    'memvane.runtime.types.TrainingGuardHandle': 'memvane.runtime.resource_coordination.TrainingGuard',
    'memvane.provider.types.ReviewedProviderHandle':
        'memvane.provider.adapters.local_embed_provider.ReviewedLocalQmdProvider',
    'memvane.wiki.pipeline.types.PipelineHandle': 'memvane.wiki.pipeline.store.PipelineStore',
}
# Value objects other domains read from an api result: the dataclass or
# __slots__ class in the owner's types.py declares their fields, and only those
# fields (and methods) may be read outside the owner. A ``with`` over the call binds the yielded value.
_VALUE_SOURCES = {
    'memvane.journal.api.resolve_endpoint': 'memvane.journal.types.VerifiedEndpoint',
    'memvane.journal.api.reader_selection': 'memvane.journal.types.ReaderSelection',
    'memvane.recall.api.query_endpoint': 'memvane.recall.types.ReaderResult',
    'memvane.recall.api.dry_run_recall': 'memvane.recall.types.DryRunRecallResult',
    'memvane.wiki.pipeline.api.publish_card': 'memvane.wiki.pipeline.types.PublishOutcome',
}
# Runtime surface (rereview 3.1): other domains call 58 runtime names, the 41
# api names plus the 17 methods of its four handles (coordinator 9, wake queue 3,
# supervisor 2, training guard 3), and read two handle attributes
# (coordinator root, supervisor status).
# Direct reads of another domain's table that the layer order keeps off that
# domain's api (S4b rule 3). Only a FROM/JOIN in a string that writes nothing
# is excused; an exception that matches no string is itself a finding.
_G9_READ_EXCEPTIONS = {
    # route (layer 2) reads (incarnation, scope_id) from the store header while it
    # classifies a local single-store route (_store_identity). store is layer 3 and
    # imports route, so route cannot call memvane.store.api without a layer
    # violation and an import cycle.
    ('memvane/route/index_host_route.py', 'store_meta'),
    # settings (layer 1) reads the same header for the install-overlay route check
    # (config._store_scope) so a route the classifier refuses names no install;
    # store and route both import settings, so neither api is reachable from it.
    ('memvane/settings/config.py', 'store_meta'),
}
_SQL_WRITE = re.compile(r'\b(INSERT|UPDATE|DELETE|REPLACE|UPSERT|CREATE|DROP|ALTER)\b', re.I)


def _dunder(name):
    return name.startswith('__') and name.endswith('__')


def _private(name):
    return name.startswith('_') and not _dunder(name)


def _finding(rule, kind, path, line, source, target, name):
    return {'rule': rule, 'kind': kind, 'file': path, 'line': line, 'source': source,
            'target': target, 'name': name}


def _class_getattr(node):
    return any(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
               and item.name in ('__getattr__', '__getattribute__') for item in node.body)


def _dataclass(node):
    for item in node.decorator_list:
        target = item.func if isinstance(item, ast.Call) else item
        if (isinstance(target, ast.Name) and target.id == 'dataclass') or (
                isinstance(target, ast.Attribute) and target.attr == 'dataclass'):
            return True
    return False


def _slots(node):
    """The string names of a class body's ``__slots__`` tuple or list, or None."""
    for item in node.body:
        if (isinstance(item, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '__slots__'
                                                 for t in item.targets)
                and isinstance(item.value, (ast.Tuple, ast.List))):
            return {e.value for e in item.value.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return None


def _protocols(tree):
    """``{class name: {member names}}`` of the module's declared shapes.

    A declared shape is a ``typing.Protocol``, a dataclass or a ``__slots__``
    class; its members are its methods, annotated names and slots.
    """
    found = {}
    for node in tree.body:
        slots = _slots(node) if isinstance(node, ast.ClassDef) else None
        if isinstance(node, ast.ClassDef) and (slots is not None or _dataclass(node) or any(
                (isinstance(b, ast.Name) and b.id == 'Protocol')
                or (isinstance(b, ast.Attribute) and b.attr == 'Protocol') for b in node.bases)):
            members = set(slots or ())
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    members.add(item.name)
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    members.add(item.target.id)
            found[node.name] = {m for m in members if not _dunder(m)}
    return found


def _protocol_members(apis, dotted):
    """Members of a declared Protocol ``module.Class``; empty (all refused) when undeclared."""
    module, _, name = dotted.rpartition('.')
    return frozenset(apis.get(module, {}).get('protocols', {}).get(name, ()))


def _api_modules(trees, contexts):
    """Describe each domain api.py/types.py: defined names, proxies, module __getattr__."""
    result = {}
    for path, tree in trees.items():
        parts = path.split('/')
        if parts[0] != 'memvane' or Path(path).stem not in _API_PARTS or path not in contexts:
            continue
        proxies = {node.name for node in tree.body if isinstance(node, ast.ClassDef) and _class_getattr(node)}
        instances = set()
        for node in tree.body:
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id in proxies):
                instances.update(t.id for t in node.targets if isinstance(t, ast.Name))
        result[_module_name(path)] = {
            'path': path, 'domain': contexts[path], 'symbols': _symbol_table(tree),
            'module': _module_name(path), 'protocols': _protocols(tree),
            'proxies': instances | proxies,
            'module_getattr': any(isinstance(n, ast.FunctionDef) and n.name == '__getattr__' for n in tree.body)}
    return result


def _resolve_from(node, module, is_package):
    base = node.module or ''
    if node.level:
        package = module.split('.') if is_package else module.split('.')[:-1]
        drop = node.level - 1
        package = package[:len(package) - drop] if drop <= len(package) else []
        base = '.'.join(package + ([base] if base else []))
    return base


def _dotted(node):
    names = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return '.'.join([node.id] + names[::-1])
    return None


def _scope_children(node):
    """Yield the nodes evaluated in this scope and collect nested scopes."""
    nested, stack = [], list(ast.iter_child_nodes(node))
    if isinstance(node, ast.Lambda):
        stack = [node.body]
    elif isinstance(node, _SCOPES):
        stack = list(node.body)
    seen = []
    while stack:
        item = stack.pop()
        seen.append(item)
        if isinstance(item, _SCOPES):
            nested.append(item)
            outer = list(getattr(item, 'decorator_list', [])) + list(getattr(item, 'bases', []))
            outer += [k.value for k in getattr(item, 'keywords', [])]
            if not isinstance(item, ast.ClassDef):
                outer += list(item.args.defaults) + [d for d in item.args.kw_defaults if d is not None]
            stack.extend(outer)
            continue
        stack.extend(ast.iter_child_nodes(item))
    return seen, nested


def _bound_names(target):
    """Names a binding target rebinds; attribute and subscript targets bind none."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _bound_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for item in target.elts for name in _bound_names(item)]
    return []


def _g1_strict(trees, contexts, apis):
    findings = []
    for path, tree in trees.items():
        source = contexts.get(path)
        if source is None:
            continue
        module, is_package = _module_name(path), path.endswith('/__init__.py')
        crossing = lambda api: api['domain'] != 'kernel' and (
            api['domain'] != source or path.startswith('hermes_adapter/'))

        def import_bindings(node):
            """Return {local name: (kind, api, name)} for api imports of another domain."""
            bound = {}
            if isinstance(node, ast.Import):
                for item in node.names:
                    api = apis.get(item.name)
                    if api and item.asname and crossing(api):
                        bound[item.asname] = ('module', api, '')
            elif isinstance(node, ast.ImportFrom):
                base = _resolve_from(node, module, is_package)
                for item in node.names:
                    local = item.asname or item.name
                    api = apis.get(base + '.' + item.name)
                    if api and crossing(api):
                        bound[local] = ('module', api, '')
                        continue
                    api = apis.get(base)
                    if api and crossing(api):
                        kind = 'proxy' if item.name in api['proxies'] else 'value'
                        bound[local] = (kind, api, item.name)
            return bound

        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = _resolve_from(node, module, is_package)
            api = apis.get(base)
            if not api or not crossing(api):
                continue
            for item in node.names:
                name = item.name
                if name == '*':
                    kind = 'star_import'
                elif _private(name):
                    kind = 'import_private'
                elif name not in api['symbols']:
                    kind = 'getattr_forward'
                elif name in api['proxies']:
                    kind = 'proxy_import'
                else:
                    continue
                findings.append(_finding('G1', kind, path, node.lineno, source, api['domain'], name))

        def classify(expr, env):
            if isinstance(expr, ast.Name):
                return env.get(expr.id)
            if isinstance(expr, ast.Attribute):
                dotted = _dotted(expr)
                api = apis.get(dotted) if dotted else None
                if api and crossing(api):
                    return ('module', api, '')
                base = classify(expr.value, env)
                if base is None:
                    return None
                if base[0] == 'module':
                    kind = 'proxy' if expr.attr in base[1]['proxies'] else 'value'
                    return (kind, base[1], expr.attr)
                return ('value', base[1], base[2] + '.' + expr.attr)
            if isinstance(expr, ast.Call):
                base = classify(expr.func, env)
                if base is None:
                    return None
                spec, kind = None, 'handle'
                if base[0] == 'value' and base[2] and '.' not in base[2] and '(' not in base[2]:
                    source = base[1]['module'] + '.' + base[2]
                    spec = _HANDLE_SOURCES.get(source)
                    if spec is None and source in _VALUE_SOURCES:
                        spec, kind = _VALUE_SOURCES[source], 'shape'
                if isinstance(spec, str):
                    return (kind, base[1], base[2] + '()', _protocol_members(apis, spec))
                if spec is not None:
                    return ('handles', base[1], base[2] + '()',
                            tuple(None if item is None else _protocol_members(apis, item) for item in spec))
                return ('value', base[1], base[2] + '()')
            if isinstance(expr, (ast.Subscript, ast.Await, ast.Starred)):
                base = classify(expr.value, env)
                return ('value', base[1], base[2]) if base else None
            return None

        def typed(annotation, env):
            """A parameter annotated with a declared handle Protocol or value type of another domain."""
            desc = classify(annotation, env) if annotation is not None else None
            if desc is None or desc[0] != 'value' or not desc[2] or '.' in desc[2] or '(' in desc[2]:
                return None
            dotted = desc[1]['module'] + '.' + desc[2]
            if dotted in _HANDLE_CLASSES:
                return ('handle', desc[1], desc[2], _protocol_members(apis, dotted))
            if dotted in _VALUE_SOURCES.values():
                return ('shape', desc[1], desc[2], _protocol_members(apis, dotted))
            return None

        def record_calls(nodes, env, local, top):
            """Handles and values passed to a top-level function of this module seed its parameters."""
            for node in nodes:
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in functions and (top or node.func.id not in local)):
                    continue
                target = functions[node.func.id]
                params = [a.arg for a in target.args.posonlyargs + target.args.args]
                named = set(params) | {a.arg for a in target.args.kwonlyargs}
                passed = []
                for index, arg in enumerate(node.args):
                    if isinstance(arg, ast.Starred):
                        break
                    if index < len(params):
                        passed.append((params[index], arg))
                passed += [(k.arg, k.value) for k in node.keywords if k.arg in named]
                for param, value in passed:
                    desc = classify(value, env)
                    if desc is not None and desc[0] in ('handle', 'shape'):
                        state['calls'].setdefault(target, {}).setdefault(param, desc)

        def visit(scope, inherited):
            nodes, nested = _scope_children(scope)
            local, seeds = set(), {}
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = scope.args
                for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
                    if arg is not None:
                        local.add(arg.arg)
                        desc = typed(getattr(arg, 'annotation', None), inherited)
                        if desc is not None:
                            seeds[arg.arg] = desc
                seeds = {**state['seeds'].get(scope, {}), **seeds}
            pairs, env = [], {}
            for node in nodes:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [a.asname or a.name.split('.')[0] for a in node.names if a.name != '*']
                    local.update(names)
                    env.update(import_bindings(node))
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        local.update(_bound_names(target))
                        pairs.append((target, node.value))
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    local.update(_bound_names(node.target))
                    if node.value is not None:
                        pairs.append((node.target, node.value))
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                    local.update(_bound_names(node.target))
                    pairs.append((node.target, node.iter))
                elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                    local.update(_bound_names(node.optional_vars))
                    pairs.append((node.optional_vars, node.context_expr))
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    local.add(node.name)
            for item in nested:
                if not isinstance(item, ast.Lambda):
                    local.add(item.name)
            env = {**{k: v for k, v in inherited.items() if k not in local}, **seeds, **env}
            changed = True
            while changed:
                changed = False
                for target, value in pairs:
                    desc = classify(value, env)
                    if desc is None:
                        continue
                    if (desc[0] == 'handles' and isinstance(target, (ast.Tuple, ast.List))
                            and len(target.elts) == len(desc[3])):
                        bound = [(element, ('value', desc[1], desc[2]) if members is None
                                  else ('handle', desc[1], desc[2], members))
                                 for element, members in zip(target.elts, desc[3])]
                    else:
                        bound = [(target, desc)]
                    for element, item in bound:
                        if not isinstance(element, ast.Name) or item[0] == 'handles':
                            item = ('value', item[1], item[2])
                        for name in _bound_names(element):
                            if name not in env:
                                env[name] = item
                                changed = True
            for node in nodes:
                if not isinstance(node, ast.Attribute):
                    continue
                base = classify(node.value, env)
                if base is None:
                    continue
                attr, api = node.attr, base[1]
                label = (base[2] + '.' if base[2] else '') + attr
                if _private(attr) and attr not in _TUPLE_ATTRS:
                    kind = 'private_attr'
                elif base[0] == 'handle' and attr not in base[3]:
                    kind = 'undeclared_handle_member'
                elif base[0] == 'shape' and attr not in base[3]:
                    kind = 'undeclared_value_member'
                elif base[0] == 'module' and attr not in api['symbols']:
                    kind = 'getattr_forward'
                elif base[0] == 'proxy':
                    kind = 'proxy_attr'
                else:
                    continue
                state['findings'].append(_finding('G1', kind, path, node.lineno, source, api['domain'], label))
            record_calls(nodes, env, local, scope is tree)
            for item in nested:
                visit(item, env)

        functions = {node.name: node for node in tree.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        state = {'seeds': {}}
        while True:
            state.update(findings=[], calls={})
            visit(tree, {})
            grown = False
            for target, params in state['calls'].items():
                for param, desc in params.items():
                    if param not in state['seeds'].setdefault(target, {}):
                        state['seeds'][target][param] = desc
                        grown = True
            if not grown:
                break
        findings.extend(state['findings'])
    return findings


def _signature(function, constants):
    """Parameter kinds, names and defaults (module constants resolved), annotations ignored."""
    args = function.args

    def default(node):
        if node is None:
            return None
        if isinstance(node, ast.Name) and node.id in constants:
            return repr(constants[node.id])
        return ast.unparse(node)
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    shape = [('positional', a.arg, default(d)) for a, d in zip(positional, defaults)]
    shape += [('vararg', args.vararg.arg, None)] if args.vararg else []
    shape += [('keyword', a.arg, default(d)) for a, d in zip(args.kwonlyargs, args.kw_defaults)]
    shape += [('kwarg', args.kwarg.arg, None)] if args.kwarg else []
    return shape


def _handle_signatures(trees, contexts, apis):
    """Each handle Protocol member must repeat its class method's signature (S4b rule 2)."""
    modules = {_module_name(path): (path, tree) for path, tree in trees.items()}
    findings = []

    def find_class(module, name, seen):
        entry = modules.get(module)
        if entry is None or (module, name) in seen:
            return None
        seen.add((module, name))
        for node in entry[1].body:
            if isinstance(node, ast.ClassDef) and node.name == name:
                return module, node
        for node in entry[1].body:
            if isinstance(node, ast.ImportFrom):
                base = _resolve_from(node, module, entry[0].endswith('/__init__.py'))
                for item in node.names:
                    if (item.asname or item.name) == name:
                        return find_class(base, item.name, seen)
        return None

    def method(module, cls, name, seen):
        """Depth-first over bases, first definition wins (the mixin order ViewStore uses)."""
        for item in cls.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                return module, item
        for base in cls.bases:
            if isinstance(base, ast.Name):
                found = find_class(module, base.id, set())
                if found and (found[0], found[1].name) not in seen:
                    seen.add((found[0], found[1].name))
                    hit = method(found[0], found[1], name, seen)
                    if hit:
                        return hit
        return None

    def constants(module):
        tree = modules[module][1]
        return {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                and isinstance(n.value, ast.Constant) for t in n.targets if isinstance(t, ast.Name)}

    for protocol, implementation in sorted(_HANDLE_CLASSES.items()):
        module, _, name = protocol.rpartition('.')
        if module not in modules:
            continue
        path, tree = modules[module]
        node = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)
        domain = contexts.get(path, '')
        if node is None:
            findings.append(_finding('G1', 'handle_protocol_missing', path, 1, domain, domain, name))
            continue
        cls_module, _, cls_name = implementation.rpartition('.')
        found = find_class(cls_module, cls_name, set())
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            hit = method(found[0], found[1], item.name, set()) if found else None
            if hit is None or _signature(item, {}) != _signature(hit[1], constants(hit[0])):
                findings.append(_finding('G1', 'handle_signature', path, item.lineno, domain, domain,
                                         name + '.' + item.name))
    return findings


def _signature_only_varargs(node, method):
    args = node.args
    named = args.posonlyargs + args.args
    if method and named and named[0].arg in ('self', 'cls'):
        named = named[1:]
    return not named and not args.kwonlyargs and (args.vararg is not None or args.kwarg is not None)


def _g5_strict(trees, contexts):
    findings, attributes = [], {}
    for path, tree in sorted(trees.items()):
        if not (path.startswith('memvane/') and path.endswith('/api.py')) or path not in contexts:
            continue
        domain = contexts[path]
        names = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == '__future__':
                continue
            names.update(n for n in _symbol_table(ast.Module(body=[node], type_ignores=[])) if not _dunder(n))

        def members(cls, prefix):
            for item in cls.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bound = [item.name]
                elif isinstance(item, (ast.Assign, ast.AnnAssign)):
                    targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                    bound = [n for t in targets for n in _bound_names(t)]
                else:
                    bound = []
                for name in bound:
                    if not _dunder(name):
                        names.add(prefix + name)
                if isinstance(item, ast.ClassDef):
                    members(item, prefix + item.name + '.')

        def walk(body, prefix, in_class):
            for node in body:
                if isinstance(node, ast.ClassDef):
                    if _class_getattr(node):
                        findings.append(_finding('G5', 'proxy_class', path, node.lineno, domain, domain, prefix + node.name))
                    walk(node.body, prefix + node.name + '.', True)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not prefix and node.name == '__getattr__':
                        findings.append(_finding('G5', 'module_getattr', path, node.lineno, domain, domain, node.name))
                    elif _signature_only_varargs(node, in_class):
                        findings.append(_finding('G5', 'varargs_forwarder', path, node.lineno, domain, domain, prefix + node.name))
                    walk(node.body, prefix + node.name + '.', False)
                else:
                    for child in ast.walk(node):
                        if isinstance(child, ast.Lambda) and _signature_only_varargs(child, False):
                            target = node.targets[0] if isinstance(node, ast.Assign) and node.targets else None
                            label = prefix + (target.id if isinstance(target, ast.Name) else '<lambda>')
                            findings.append(_finding('G5', 'varargs_forwarder', path, child.lineno, domain, domain, label))

        walk(tree.body, '', False)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                members(node, node.name + '.')
        for node in ast.walk(tree):
            label = None
            if isinstance(node, ast.ImportFrom) and node.module == 'importlib':
                label = next((a.name for a in node.names if a.name == 'import_module'), None)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == '__import__':
                label = '__import__'
            elif isinstance(node, ast.Attribute) and node.attr == 'import_module':
                label = 'import_module'
            if label:
                findings.append(_finding('G5', 'dynamic_import', path, node.lineno, domain, domain, label))
        attributes[path] = len(names)
        if len(names) > _API_NAME_LIMITS.get(domain, 30):
            findings.append(_finding('G5', 'public_attributes', path, 1, domain, domain, str(len(names))))
    return findings, attributes


def _g9_strict(trees, contexts):
    docstrings = set()
    for tree in trees.values():
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    docstrings.add(id(first.value))
    strings = []
    for path, tree in trees.items():
        if path in contexts:
            strings.extend((path, node) for node in ast.walk(tree)
                           if isinstance(node, ast.Constant) and isinstance(node.value, str)
                           and id(node) not in docstrings)
    owners = {}
    for path, node in strings:
        for table in _CREATE_TABLE.findall(node.value):
            owners.setdefault(table, set()).add(contexts[path])
    findings, excused = [], set()
    for path, node in strings:
        source = contexts[path]
        for keyword, table in _TABLE_USE.findall(node.value):
            owned = owners.get(table)
            if (owned and source not in owned and (path, table) in _G9_READ_EXCEPTIONS
                    and keyword.upper() in ('FROM', 'JOIN') and not _SQL_WRITE.search(node.value)):
                excused.add((path, table))
                continue
            if owned and source not in owned:
                for owner in sorted(owned):
                    findings.append(_finding('G9', ' '.join(keyword.split()).lower(), path, node.lineno,
                                             source, owner, table))
    for path, table in sorted(_G9_READ_EXCEPTIONS - excused):
        if path in contexts:
            for owner in sorted(owners.get(table, ())) or [contexts[path]]:
                findings.append(_finding('G9', 'unused_read_exception', path, 1, contexts[path], owner, table))
    return findings, {table: sorted(domains) for table, domains in sorted(owners.items())}


_PROVIDER_PATH_LITERAL = re.compile(r'provider[/.]adapters')


def _provider_path_literals(trees, contexts):
    """G1: the provider file locations are named only in kernel/bundle_paths.py and provider."""
    findings = []
    for path, tree in trees.items():
        if (path == 'memvane/kernel/bundle_paths.py' or path.startswith('memvane/provider/')
                or '/tests/' in path):
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and _PROVIDER_PATH_LITERAL.search(node.value)):
                findings.append(_finding('G1', 'provider_path_literal', path, node.lineno,
                                         contexts[path], 'provider', node.value[:80]))
    return findings


def _test_package(dotted):
    """True when a dotted name is test code: the tests package or a memvane/**/tests module."""
    parts = dotted.split('.')
    return parts[0] == 'tests' or (parts[0] == 'memvane' and 'tests' in parts[1:])


def _product_test_imports(trees, contexts):
    """G1: product code never reaches test code, whether by a top-level, delayed or string import."""
    findings = []
    for path, tree in trees.items():
        if path not in contexts or '/tests/' in path or path.startswith(('test/', 'tests/')):
            continue
        seen = set()
        for line, kind, dotted in _python_references(tree, _module_name(path), path.endswith('/__init__.py')):
            if _test_package(dotted) and (line, dotted) not in seen:
                seen.add((line, dotted))
                findings.append(_finding('G1', 'test_import', path, line, contexts[path], 'tests', dotted))
    return findings


def strict_checks(trees, contexts):
    """Return (findings, metrics) for the strict G1/G5/G9 rules over parsed modules."""
    apis = _api_modules(trees, contexts)
    g5, attributes = _g5_strict(trees, contexts)
    g9, owners = _g9_strict(trees, contexts)
    findings = (_g1_strict(trees, contexts, apis) + _handle_signatures(trees, contexts, apis)
                + _provider_path_literals(trees, contexts) + _product_test_imports(trees, contexts) + g5 + g9)
    unique = {(f['rule'], f['kind'], f['file'], f['line'], f['name'], f['target']): f for f in findings}
    ordered = sorted(unique.values(), key=lambda f: (f['rule'], f['target'], f['file'], f['line'], f['kind'], f['name']))
    return ordered, {'api_attributes': attributes, 'api_name_limits': dict(_API_NAME_LIMITS),
                     'table_owners': owners}


def strict_line(finding):
    return '{file}:{line}:{target}:{kind}:{name}'.format(**finding)


def inspect(config, baseline=None, root=ROOT):
    snapshot, io, errors = old_guard.scan(root, config)
    files, ranks = snapshot['policy']['modules'], snapshot['policy']['contexts']
    trees = {p: ast.parse((root / p).read_text(encoding='utf8'), filename=p)
             for p in files if (root / p).is_file()}
    issues = {f'G{i}': [] for i in range(1, 9)}
    stdlib = _stdlib()
    issues['G1'].extend(errors)
    issues['G1'].extend(f'pinned_path:{path}' for path in config['pinned_paths']
                        if not (root / path).exists())
    names = {_module_name(path): path for path in trees}
    for src, tree in trees.items():
        for lineno, dst in _import_targets(tree, src, names):
            if dst not in files:
                continue
            left, right = files[src]['context'], files[dst]['context']
            hermes_boundary = src.startswith('hermes_adapter/') and dst.startswith('memvane/')
            if right == 'kernel' or (left == right and not hermes_boundary):
                continue
            edge = f'{src}:{lineno}:{dst}'
            if dst.startswith('memvane/') and not dst.endswith(('/api.py', '/types.py')):
                issues['G1'].append(edge)
            if not hermes_boundary and left != 'app' and ranks[right] >= ranks[left]:
                issues['G2'].append(edge)
    kernel = [p for p in trees if p.startswith('memvane/kernel/') and not p.endswith('/__init__.py')]
    size = sum(snapshot['file_sizes'][p] for p in kernel)
    if size > 1500:
        issues['G3'].append(f'kernel_lines:{size}')
    if len(kernel) > 14:
        issues['G3'].append(f'kernel_modules:{len(kernel)}')
    for path in kernel:
        if snapshot['file_sizes'][path] > 250:
            issues['G3'].append(f'{path}:lines:{snapshot["file_sizes"][path]}')
        for node in ast.walk(trees[path]):
            if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('memvane.') and not node.module.startswith('memvane.kernel'):
                issues['G3'].append(f'{path}:{node.lineno}:domain_import:{node.module}')
            if isinstance(node, ast.Import):
                for item in node.names:
                    if item.name.startswith('memvane.') and not item.name.startswith('memvane.kernel'):
                        issues['G3'].append(f'{path}:{node.lineno}:domain_import:{item.name}')
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(r'\bCREATE\s+TABLE\b', node.value, re.I):
                issues['G3'].append(f'{path}:{node.lineno}:sqlite_ddl')
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and re.fullmatch(r'(?:memvane|laya|qmd)-[a-z0-9-]+-v[0-9]+', node.value)):
                issues['G3'].append(f'{path}:{node.lineno}:schema_id')
    domain_lines = Counter()
    for path, lines in snapshot['file_sizes'].items():
        if path.startswith('memvane/') and path in files:
            domain_lines[files[path]['context']] += lines
    for domain, lines in domain_lines.items():
        if domain not in ('kernel', 'learning') and lines > _DOMAIN_LINES.get(domain, 8000):
            issues['G4'].append(f'{domain}:lines:{lines}')
    old = baseline or {}
    for kind, ceiling in (('file_sizes', 800), ('function_sizes', 150)):
        prior = old.get('size_exceptions', {}).get(kind, {})
        for name, amount in snapshot[kind].items():
            if amount > max(ceiling, prior.get(name, 0)):
                issues['G4'].append(f'{kind}:{name}:{amount}')
    domains = [x for x in ranks if x not in ('kernel', 'app')]
    for domain in domains:
        directory = root / 'memvane' / domain
        for required in ('README.md', 'api.py', 'types.py'):
            if not (directory / required).is_file():
                issues['G5'].append(f'{domain}:missing:{required}')
        path = 'memvane/' + domain + '/api.py'
        if path not in trees:
            continue
        if snapshot['file_sizes'][path] > 250:
            issues['G5'].append(f'{path}:lines:{snapshot["file_sizes"][path]}')
        exported = {name for name in _symbol_table(trees[path]) if not name.startswith('_')}
        if len(exported) > _API_NAME_LIMITS.get(domain, 30):
            issues['G5'].append(f'{path}:public_names:{len(exported)}')
        own = 'memvane.' + domain.replace('/', '.') + '.types'
        for node in trees[path].body:
            if isinstance(node, ast.ImportFrom):
                module = node.module or ''
                if node.level:
                    package = _module_name(path).split('.')[:-1]
                    package = package[:len(package) - node.level + 1]
                    module = '.'.join(package + ([module] if module else []))
                if (module not in ('__future__', own) and not module.startswith('memvane.kernel')
                        and module.split('.')[0] not in stdlib):
                    issues['G5'].append(f'{path}:{node.lineno}:top_import:{module}')
            elif isinstance(node, ast.Import):
                for item in node.names:
                    if (not item.name.startswith('memvane.kernel')
                            and item.name.split('.')[0] not in stdlib):
                        issues['G5'].append(f'{path}:{node.lineno}:top_import:{item.name}')
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == '__all__' for t in targets):
                    try:
                        exported = ast.literal_eval(node.value)
                    except (ValueError, TypeError):
                        issues['G5'].append(f'{path}:{node.lineno}:dynamic_exports')
                    else:
                        if not isinstance(exported, (tuple, list)) or any(
                                not isinstance(x, str) or x.startswith('_') for x in exported):
                            issues['G5'].append(f'{path}:{node.lineno}:private_exports')
    closures = _hook_closures(snapshot, trees)
    for action, closure in closures.items():
        if not closure:
            issues['G6'].append(f'{action}:missing_target')
        if baseline:
            issues['G6'].extend(f'{action}:new:{p}' for p in sorted(set(closure) - set(baseline.get('hook_closures', {}).get(action, []))))
    for path, findings in io.items():
        if path.endswith('/types.py') or '/domain/' in path:
            issues['G7'].extend(path + ':' + finding for finding in findings)
            for node in ast.walk(trees[path]):
                if isinstance(node, ast.Call) and (
                        isinstance(node.func, ast.Name) and node.func.id == '__import__'
                        or isinstance(node.func, ast.Attribute) and node.func.attr == 'import_module'):
                    issues['G7'].append(f'{path}:{node.lineno}:dynamic_import')
    for path, tree in trees.items():
        if '/adapters/' not in path:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and '.application' in (node.module or ''):
                issues['G7'].append(f'{path}:{node.lineno}:adapter_to_application')
            if isinstance(node, ast.Import):
                issues['G7'].extend(f'{path}:{node.lineno}:adapter_to_application' for item in node.names if '.application' in item.name)
    contexts = {p: files[p]['context'] for p in trees}
    issues['G8'], unknown, test_g1 = test_checks(root, trees, contexts)
    strict = strict_checks(trees, contexts)
    return (snapshot, closures, {key: sorted(set(value)) for key, value in issues.items()}, unknown, strict,
            test_g1)


def _tests_report(g8, unknown, test_g1):
    """Per-file and per-folder counts of the findings located in test files.

    A patch target outside the product whose root is a standard library module
    (``time.time``, ``sys.argv``) is external; any other is unresolved, usually a
    module loaded by file path that the guard cannot follow.
    """
    stdlib = _stdlib()
    external = [line for line in unknown if line.split(':')[2].split('.')[0] in stdlib]
    unresolved = [line for line in unknown if line not in external]
    keys = ('G1', 'G8', 'unresolved_patch_targets', 'external_patch_targets')
    by_file, by_dir = {}, {}
    for key, lines in zip(keys, (test_g1, g8, unresolved, external)):
        for line in lines:
            path = line.split(':', 1)[0]
            by_file.setdefault(path, dict.fromkeys(keys, 0))[key] += 1
            folder = path.split('/tests/', 1)[0] + '/tests' if path.startswith('memvane/') else _test_source(path)
            by_dir.setdefault(folder, dict.fromkeys(keys, 0))[key] += 1
    return {'counts': {'G1': len(test_g1), 'G8': len(g8), 'unresolved_patch_targets': len(unresolved),
                       'external_patch_targets': len(external)},
            'G1': test_g1, 'unresolved_patch_targets': unresolved, 'by_file': by_file, 'by_dir': by_dir,
            'exceptions': sorted(f'{path}:{dotted}' for path, dotted in _TEST_G1_EXCEPTIONS)}


def _csv(value):
    return [item.strip() for item in value.split(',') if item.strip()] if value else []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=str(ROOT),
                        help='repository root to inspect (default: this checkout)')
    parser.add_argument('--context-map', default=str(Path(__file__).resolve().parent / 'context-map.json'),
                        help='context map JSON path (default: tests/structure/context-map.json)')
    parser.add_argument('--baseline', default=str(Path(__file__).resolve().parent / 'v1-baseline.json'))
    parser.add_argument('--write-baseline', action='store_true')
    parser.add_argument('--rules', type=_csv, default=[],
                        help='comma-separated rules to report, e.g. G1,G5,G9 (default: all)')
    parser.add_argument('--domain', type=_csv, default=[],
                        help='report only strict findings whose crossed api or table owner is one of these domains')
    parser.add_argument('--source', type=_csv, default=[],
                        help='report only strict findings located in these domains, and only G8 and test '
                             'findings of test files these owners hold (a domain, tests/<X> or test)')
    parser.add_argument('--tests', action='store_true',
                        help='add per-file test G1, G8 and unresolved patch counts; test G1 counts toward '
                             'the exit status')
    parser.add_argument('--strict', action='store_true',
                        help='count strict G1/G5/G9 findings toward the exit status')
    args = parser.parse_args()
    root = Path(args.root).resolve()
    config = json.loads(Path(args.context_map).read_text(encoding='utf8'))
    baseline_path = Path(args.baseline)
    baseline = json.loads(baseline_path.read_text(encoding='utf8')) if baseline_path.exists() else None
    snapshot, closures, issues, unknown, strict, test_g1 = inspect(config, baseline, root=root)
    if args.write_baseline:
        exceptions = {kind: {p: n for p, n in snapshot[kind].items() if n > limit}
                      for kind, limit in (('file_sizes', 800), ('function_sizes', 150))}
        baseline = {'size_exceptions': exceptions, 'hook_closures': closures}
        baseline_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
        snapshot, closures, issues, unknown, strict, test_g1 = inspect(config, baseline, root=root)
    if args.source:
        # G8 and test findings are located in test files; keep those of the chosen owners.
        located = lambda line: _test_source(line.split(':', 1)[0]) in args.source
        issues['G8'] = [line for line in issues['G8'] if located(line)]
        unknown = [line for line in unknown if located(line)]
        test_g1 = [line for line in test_g1 if located(line)]
    findings, strict_metrics = strict
    findings = [f for f in findings if (not args.domain or f['target'] in args.domain)
                and (not args.source or f['source'] in args.source)]
    strict_issues = {rule: [strict_line(f) for f in findings if f['rule'] == rule] for rule in ('G1', 'G5', 'G9')}
    by_domain = {}
    for finding in findings:
        row = by_domain.setdefault(finding['target'], {})
        row[finding['rule']] = row.get(finding['rule'], 0) + 1
    if args.rules:
        issues = {k: v for k, v in issues.items() if k in args.rules}
        strict_issues = {k: v for k, v in strict_issues.items() if k in args.rules}
        by_domain = {d: {k: n for k, n in row.items() if k in args.rules} for d, row in by_domain.items()}
        by_domain = {d: row for d, row in by_domain.items() if row}
    limitations = [
        'G1 and G2 cover resolved import statements in classified source modules; nonliteral dynamic imports are not classified',
        'G6 closure follows static top-level imports and requires hook target verification',
        'G7 adapter relative imports and indirect I/O require further analysis',
        'G8 examines statically identifiable Python patch calls under test/, tests/ and memvane/**/tests/; patch targets in JavaScript embedded Python and dynamic targets are not resolved',
        'test G1 reads import statements, literal import_module/__import__ arguments, patch and patch.object targets, and import or patch text inside string literals and .mjs files (comments included); relative imports inside strings, python -m module arguments and computed names are not read',
        'strict G1 follows names bound from another domain api through assignment, call, subscript, with and for within a scope, into parameters annotated with a declared handle Protocol or value type, and into the parameters of a top-level function of the same module that a call passes a handle or value to (positional before any *args, or by keyword); methods, nested functions, other modules and returned values are not followed',
        'strict G9 reads Python string literals only; table names built at run time and SQL in JavaScript are not checked']
    report = {'counts': {k: len(v) for k, v in issues.items()},
              'issues': issues, 'unknown_patch_targets': unknown,
              'strict_counts': {k: len(v) for k, v in strict_issues.items()},
              'strict_issues': strict_issues, 'strict_by_domain': by_domain,
              'strict_metrics': strict_metrics, 'limitations': limitations,
              'metrics': snapshot['metrics']}
    if args.tests:
        report['tests'] = _tests_report(issues.get('G8', []) if not args.rules or 'G8' in args.rules else [],
                                        unknown, test_g1 if not args.rules or 'G1' in args.rules else [])
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    failing = (any(issues.values()) or (args.strict and any(strict_issues.values()))
               or (args.tests and bool(report['tests']['G1'])))
    return 1 if failing else 0


if __name__ == '__main__':
    sys.exit(main())
