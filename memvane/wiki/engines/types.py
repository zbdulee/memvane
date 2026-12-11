"""Value types for extraction engines."""

import re

from memvane.settings.types import REASONING_EFFORTS

LIMIT_REASON = 'provider_limit'
TRANSPORT_WAIT_REASON = 'extractor_transport_wait'
DEFAULT_MODELS = {"claude": "claude-haiku-5-5", "codex": "gpt-6-luna", "hermes": None}
CLI_CHOICES = ("host", *DEFAULT_MODELS)
EFFORT_PHASES = ("generation", "verify", "semanticDedup")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
HERMES_ROUTE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}:[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,191}")


def valid_model(engine, model):
    if not isinstance(model, str):
        return False
    if engine == "hermes":
        return HERMES_ROUTE.fullmatch(model) is not None and model.partition(":")[0] not in {"custom", "moa"}
    return MODEL_ID.fullmatch(model) is not None


def valid_effort_choice(cli, phase, effort):
    return (cli in tuple(DEFAULT_MODELS) and phase in EFFORT_PHASES
            and isinstance(effort, str) and effort in REASONING_EFFORTS)
