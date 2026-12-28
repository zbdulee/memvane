#!/usr/bin/env python3
"""Codex headless extractor adapter. payload(stdin) -> {"candidates":[...]}(stdout)."""

import sys
from memvane.wiki.engines.extractors import lib
from memvane.wiki.engines.types import DEFAULT_MODELS

# A wiki call reads untrusted source text, and `-s read-only` still allows reading any file, so the
# nested Codex has the tools that run commands, read files or browse turned off. Codex cannot empty its
# tool list: some models still list agent spawning and `apply_patch`. `code_mode_host` matters for
# models that call tools from a script: without it `apply_patch` still checks lines against any file.
# The learning teacher keeps its own list.
_TOOL_FEATURES = ('plugins', 'apps', 'browser_use', 'in_app_browser', 'computer_use', 'shell_tool',
                  'multi_agent', 'multi_agent_v2', 'view_image', 'image_generation', 'code_mode_host',
                  'memories', 'goals')
TOOL_OVERRIDES = ('approval_policy="never"', 'web_search="disabled"',
                  *(f"features.{name}=false" for name in _TOOL_FEATURES))


def build_command(b, p, effort=None, *, model=DEFAULT_MODELS["codex"]):
    args = [b, "exec", "-s", "read-only", "--skip-git-repo-check",
            "--ephemeral", "--ignore-user-config", "--ignore-rules", "--model", model]
    for override in TOOL_OVERRIDES:
        args += ["-c", override]
    if effort:
        args += ["-c", f"model_reasoning_effort={effort}"]
    return args + [p]


def main():
    return lib.run_adapter(
        "codex",
        "MEMVANE_EXTRACTOR_CODEX_BIN",
        build_command,
        engine="codex",
        supports_effort=True,
    )


if __name__ == "__main__":
    sys.exit(main())
