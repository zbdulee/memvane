#!/usr/bin/env python3
"""Claude headless extractor adapter. payload(stdin) -> {"candidates":[...]}(stdout)."""

import sys
from memvane.wiki.engines.extractors import lib
from memvane.wiki.engines.types import DEFAULT_MODELS

def build_command(b, p, effort=None, *, model=DEFAULT_MODELS["claude"]):
    args = [b, "-p", "--safe-mode", "--tools", "", "--permission-mode", "plan",
            "--output-format", "text", "--no-session-persistence", "--model", model]
    if effort:
        args += ["--effort", effort]
    return args + [p]


def main():
    return lib.run_adapter(
        "claude",
        "MEMVANE_EXTRACTOR_CLAUDE_BIN",
        build_command,
        engine="claude",
        supports_effort=True,
    )


if __name__ == "__main__":
    sys.exit(main())
