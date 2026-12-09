---
name: ui
description: Use when the user asks to open, close, or configure the MemVane web dashboard — e.g. "memvane 대시보드 열어줘", "모니터링 웹 열어줘", "memvane 위키 브라우저 열어줘", "memvane recall 테스트 화면 열어줘", "memvane 대시보드 닫아줘", "세션 시작할 때 memvane 대시보드 자동으로 열어줘", "자동 열기 꺼줘", "open the memvane dashboard". Starts or reuses one local dashboard server on 127.0.0.1 and opens it in the browser.
---

# UI

Open the MemVane local web dashboard: one window for every onboarded project and its linked worktrees (Overview, Wiki, Recall, Runtime, and Settings). The server listens on `127.0.0.1` only and stops by itself when no dashboard tab has been open for the idle time (30 minutes by default).

## Workflow

1. Resolve the plugin root (the wrapper derives the core path from its own location):

   ```bash
   ROOT="${CLAUDE_PLUGIN_ROOT:-${PLUGIN_ROOT:-$(git rev-parse --show-toplevel)}}"
   ```

2. Run the command that fits the request:

   ```bash
   python3 -B "$ROOT/skills/ui/scripts/ui.py" open --cwd "$PWD"               # "대시보드 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" open --cwd "$PWD" --tab wiki    # "위키 브라우저 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" open --cwd "$PWD" --tab recall  # "recall 테스트 화면 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" open --cwd "$PWD" --tab runtime # "런타임/학습 모니터 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" open --cwd "$PWD" --tab settings # "위키 모델 설정 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" stop                            # "대시보드 닫아줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" pref --auto-open on             # "세션 시작할 때 자동으로 열어줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" pref --auto-open off            # "자동 열기 꺼줘"
   python3 -B "$ROOT/skills/ui/scripts/ui.py" status                          # is it running, which port
   python3 -B "$ROOT/skills/ui/scripts/ui.py" comments --status open          # read open UI feedback comments
   python3 -B "$ROOT/skills/ui/scripts/ui.py" comments --resolve <commentId>  # mark a UI comment resolved
   ```

3. Report from the JSON on stdout:
   - `opened: true`: say the dashboard opened and give `url`. The `url` carries no access code; never add one.
   - `opened: false`: give `manualUrl` and say it works once and only for 120 seconds. `reason` says why the browser was not opened (`ssh`, `no_display`, `sandbox`, `headless`, `open_failed`). Over SSH, give the `hint` port-forwarding command. When a host sandbox blocked the start, ask the user to approve running the command outside the sandbox or to run it in their own terminal.
   - `status: error`: report `error` as is.

## Rules

- Do not paste `manualUrl` into files, commits or logs; it is a one-time login link.
- The dashboard inspects project state and lets users adjust wiki/teacher/selector/search-need model settings and UI preferences. Users can opt in (`Runtime` settings or `pref --comments on`, off by default) to leave MemVane UI feedback comments anchored to any tab or picked element via the `코멘트` drawer (`comments --status open` / `--resolve <id>`). When running from an installed plugin cache, write controls are available by default unless the server started with `--read-only`. The dashboard supports explicit `previewSha256`-confirmed controls: manual index sync, confirmed disconnect from the project tree, state/runtime cleanup, teacher toggle, selector rollback, and single-card or bulk wiki re-verify (`다시 검수`) / re-compile (`원문 재추출`) on the main checkout. Use `memvane:setup` or ask the agent in natural language to onboard a new project. The other MemVane skills also support index sync, wiki compile, and learning.
- `pref --auto-open on|off` stores the session-start auto-open preference; it is off by default.

- Use the MemVane skip-paths skill for project exclusion paths.
