#!/usr/bin/env python3
"""Hermes headless extractor adapter. payload(stdin) -> {"candidates":[...]}(stdout)."""

import sys
from memvane.wiki.engines.extractors import lib

# NOTE: hermes has no documented flag to disable session/checkpoint persistence
# (unlike claude --no-session-persistence / codex --ephemeral). `-z --safe-mode`
# is the most isolated one-shot mode available; a session record may still land in
# ~/.hermes. Add a suppression flag here if/when hermes exposes one.
def build_command(b, p, effort=None, *, model=None):
    command = [b, "-z", p, "--safe-mode", "--ignore-user-config", "--ignore-rules", "-t", ""]
    if effort:
        command.extend(["--reasoning", effort])
    if model:
        provider, _, model_id = model.partition(":")
        command.extend(["--provider", provider, "--model", model_id])
    return command


def main():
    return lib.run_adapter(
        "hermes",
        "MEMVANE_EXTRACTOR_HERMES_BIN",
        build_command,
        engine="hermes",
        supports_effort=True,
    )


if __name__ == "__main__":
    sys.exit(main())
