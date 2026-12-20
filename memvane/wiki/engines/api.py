"""Public extractor context rendering."""
from __future__ import annotations


def render_existing_context_section(wiki):
    from memvane.wiki.engines.extractors.lib import render_existing_context_section as implementation
    return implementation(wiki)


def builtin_adapter_argv(engine):
    from memvane.wiki.engines.execution import _builtin_adapter_argv as implementation
    return implementation(engine)


def reasoning_effort_audit(raw, requested=None, reason="capability_not_declared", capability_declared=True):
    from memvane.wiki.engines.execution import reasoning_effort_audit as implementation
    return implementation(raw, requested, reason, capability_declared)


def resolve_extractor_argv(compile_cfg, engine, builtins=None):
    from memvane.wiki.engines.execution import resolve_extractor_argv as implementation
    return implementation(compile_cfg, engine, builtins)


def extractor_binary_identity(engine, cwd):
    from memvane.wiki.engines.extractors.lib import binary_identity
    return binary_identity(engine, f"MEMVANE_EXTRACTOR_{engine.upper()}_BIN", cwd)


def run_extractor(argv, payload, timeout, root):
    from memvane.wiki.engines.execution import run_extractor as implementation
    return implementation(argv, payload, timeout, root)


def planned_verify_invocation(engine, payload):
    from memvane.wiki.engines.extractors.lib import planned_verify_invocation as implementation
    return implementation(engine, payload)


def released_verify_prompts(payload):
    from memvane.wiki.engines.extractors.lib import released_verify_prompts as implementation
    return implementation(payload)


def call_paid(root, engine, key, proof, invoke, *, admit=None, claim_token=None, single_entry=False,
              source_guard=None):
    from memvane.wiki.engines.execution import call_paid as implementation
    return implementation(root, engine, key, proof, invoke, admit=admit, claim_token=claim_token,
                          single_entry=single_entry, source_guard=source_guard)


def provider_limits(root):
    from memvane.wiki.engines.execution import provider_limits as implementation
    return implementation(root)


def refresh_provider_auth(root):
    from memvane.wiki.engines.execution import refresh_provider_auth as implementation
    return implementation(root)


def complete_attempt(root, key, proof, *, claim_token=None):
    from memvane.wiki.engines.execution import complete_attempt as implementation
    return implementation(root, key, proof, claim_token=claim_token)


def budget_of(compile_cfg):
    from memvane.wiki.engines.call_budget import budget_of as implementation
    return implementation(compile_cfg)


def decode_source_bounded(data, max_chars):
    from memvane.wiki.engines.call_budget import decode_source_bounded as implementation
    return implementation(data, max_chars)


def source_body_hash(text):
    from memvane.wiki.engines.call_budget import source_body_hash as implementation
    return implementation(text)


def extractor_settings(*, home=None):
    from memvane.wiki.engines.model_catalog import installed_clis
    from memvane.wiki.engines.user_settings import settings
    return {**settings(home=home), "installedClis": installed_clis()}


def set_extractor_cli(cli, *, phase=None, home=None):
    from memvane.wiki.engines.user_settings import set_cli
    return set_cli(cli, phase=phase, home=home)



def extractor_models(cli):
    from memvane.wiki.engines.model_catalog import discover
    return discover(cli)


def set_extractor_model(cli, model, *, phase=None, home=None):
    from memvane.wiki.engines.user_settings import set_model
    return set_model(cli, model, phase=phase, home=home)


def set_extractor_effort(cli, phase, effort, *, home=None):
    from memvane.wiki.engines.user_settings import set_effort
    return set_effort(cli, phase, effort, home=home)
