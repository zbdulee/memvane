---
name: setup
description: Use for an explicit MemVane onboarding of a project onto memvane-db, preparing the local MemVane embedding runtime, an explicit learning profile. Produces reviewed plans; applies only on explicit request.
---

# Setup: MemVane onboarding

Users can ask “이 프로젝트 MemVane 온보딩해줘”, “MemVane 색인 준비 상태 보여줘”, “인덱스 활성화해줘”. Always name the project root and show the result of each phase.

Install this host plugin through its marketplace before using this skill. Plugin registration and hook trust are separate host actions; this skill never changes them. Resolve `ROOT` from a verified host plugin-root variable (`CLAUDE_PLUGIN_ROOT` or `PLUGIN_ROOT`), or from the absolute path of this `SKILL.md` by ascending two directories, and verify `ROOT/entry/setup.py` exists. Never infer the plugin root from the target project git root. Run every action through `python3 "$ROOT/entry/setup.py" <action> --project "$PROJECT_ROOT" ...` (it disables bytecode).

A project without a selected MemVane route gets no recall, indexing, compile or learning work. Its SessionStart shows one short notice line, plus one answer-command line for the agent, when it has `.memvane/settings.json`; this skill is the onboarding path the notice names.

## Onboarding notice answers

The notice's second line, `[memvane] onboarding-answer <JSON>`, holds the exact commands as `argv` (run as is) and `shell` strings. When the user declines, run the matching one: `skip` (`onboarding-skip --session <id>`) hides the notice for that host session only, kept for 30 days (offered only when the event carried a session id), and `never` (`onboarding-never`) hides it in every later session of that project. `onboarding-status` shows the answer. The answer is kept per project under `~/.local/state/memvane/v2/onboarding/`, outside the repository, so it never affects another project or a teammate. It only hides the notice; it never selects a route or starts indexing, wiki generation or learning. When the user explicitly asks to onboard a project, run `onboarding-resume --project "$PROJECT_ROOT"` first so the notice comes back if this onboarding is not completed.

## Minimal settings

Onboarding reads `.memvane/settings.json` with required `name` and optional `skipPaths`, `diagnostics`, `contextLearning`, and `sharedLearning`. Other keys or an invalid `name` or `skipPaths` refuse as `minimal_settings_required`; report that and ask the user to write the minimal file (the `name` slug derives the raw collection `<slug>` at the project root and the wiki collection `<slug>-wiki` at `.memvane/wiki`). Outside the learning operations described below, never rewrite settings.json on the user's behalf. A selected route binds the resolved settings identity, so editing `skipPaths` keeps it selected; changing `name` changes the identity and blocks the route as `route_settings_changed`.

`skipPaths` accepts ordered Git ignore patterns relative to the project root. For example, `/docs/draft.md` excludes that file from wiki generation and new edit captures. Use the `skip-paths` skill for exclusion requests.

Projects that only have `.auto-context/` need the owner to move it to `.memvane/` before onboarding.

## Embedding runtime

The provider is the MemVane embedding runtime under `~/.local/state/memvane/v2/embed-runtime`; check it with `index-runtime-status`. When it is missing on a new machine, `provision-index-runtime --approve-index-runtime-download` builds it: Node comes from `PATH` first, then mise/fnm/nvm/volta/asdf/Homebrew installs, accepted only for a supported major (22, 24 or 26); the pinned lock `locks/laya-embed-runtime` installs node-llama-cpp 3.18.1 and its prebuilt native package with `npm ci --ignore-scripts`; the GGUF is downloaded from its pinned URL and accepted only with the pinned sha256. Pass `--provider-model-file` with an absolute path that has no symlink in it to use an existing local copy of that exact GGUF instead of downloading the model; the npm packages still come from the registry, so `--approve-index-runtime-download` is needed then too. When provisioning ends with `laya_embed_runtime_download_failed` (the model host cannot be reached or no longer serves that revision) or `laya_embed_runtime_model_sha_mismatch` (the bytes received are not the pinned file), nothing was installed: tell the user that the pinned model file could not be fetched, and that a copy of the exact file (the name and sha256 in `docs/architecture.md`) obtained another way can be given with `--provider-model-file`. Never accept a file whose sha256 differs. State the network scope (npm registry, model host) before asking for approval. `gc-index-runtime` lists generations; with `--approve-index-runtime-gc` it removes those that are neither active, previous, nor named by an install attestation.

## Moved project folder

Moving or renaming a selected project's folder stops recall, indexing and learning there; no command moves the install to the new path. While the index still exists and the folder stayed on its volume, moving it back to its original path makes the same install work again, so suggest that first. To keep the new location, the user moves the folder back, asks for `restore-index-origin`, moves it again and onboards. Once the index is removed, moving the folder back does not help: a new onboarding is needed. A folder that went to another volume counts as a new folder even when it is moved back. When such a folder is back at its original path, run `restore-index-origin` on the user's request before onboarding. If it returns `restored`, the index was still there: onboard next. If it refuses as `sync_owner_lock_unavailable`, the index may already be removed: note the `stateRoot` value in the `route.json` of the project's `.memvane` folder (a later restore needs it as `--state-root`). The user then deletes exactly two files from that folder, `route.json` and `selection.json`, keeps everything else in it, and onboards. If prepare then refuses as `initial_build_already_registered`, the index was still there: restore, then onboard.

While the original path stays empty for 24 hours, background maintenance can remove that install's index. On macOS it keeps the index as long as the folder still exists on the volume that holds the MemVane state folder, the Trash included. On Linux a folder moved under another parent, and on any system a folder moved to another volume, is treated as gone. Once the index is removed, `plan-fresh-wiki-origin` accepts, at the original or the new location, the same folder and lists its old pointers under `replacesForeignPointers`; a copy, or a folder moved to another volume, is still refused as `project_selection_already_exists`. Onboarding again creates a new install, and its learning history does not continue. Never delete the pointer files yourself; do it only on the user's explicit request.

## State cleanup

`state-cleanup` (no `--project`) lists what a cleanup would remove and writes nothing: each entry of `~/.local/state/memvane/v2/installs` with `action` (`remove` or `keep`), `reason`, the project it belonged to and its size, plus the embedding runtime generations of `gc-index-runtime` under `indexRuntime`. An install is `remove released` only when its project folder exists and no pointer in it names that install; `selected`, `building`, `project_unreachable` (the project folder is not there, possibly an unmounted volume), `pointer_unreadable` and `unrecognized` entries are kept. The preview also prints `previewSha256`, the identity of exactly that removal list. Show the list and the total size to the user. Only after the user approves that list, run `state-cleanup --approve-state-cleanup <previewSha256>` with the value of the preview they saw; it removes the `remove` rows (each install with its `vector-cache/`) and the unused runtime generations. If the list has changed since (`rejected`, `state_cleanup_preview_changed`), nothing is removed and the answer is the current preview: show it and ask again. A `partial` result names what stayed and why (`busy`: a sync or setup holds that install; ask again later).

`state-cleanup --all-state` previews the removal of every per-user root (state, support and cache directories: selected installs, their stores, learning namespaces and runtimes). Run `state-cleanup --all-state --approve-state-cleanup <previewSha256>` (the value of that `--all-state` preview) only when the user asked, in their own words, to delete everything, and has approved that preview. A tree an interrupted removal left (`memvane.removing-<pid>` beside a root) is listed and removed by the next run. Never widen a plain cleanup request to `--all-state`. Tell the user that every project then needs onboarding again and that the plugin should be removed afterwards, since a running session recreates the base directories. No cleanup touches a project's `.memvane/` folder or `~/.config/memvane`.

## Onboarding

Onboarding is a reviewed setup operation for the requested project. Confirm the project root, collection roots, plugin version, provider identity and resource scope. Apply only the user's authorization for the reviewed operation. The project needs minimal settings and its wiki under `.memvane/wiki`; the raw collection is the project root.

The installation pointers and wiki keeper must remain untracked so the keeper preserves the wiki directory across branch changes. After activation succeeds, tell the user to add these lines to the project's `.gitignore`; never edit that file on their behalf. Files already tracked must be untracked separately:

```gitignore
.memvane/route.json
.memvane/selection.json
.memvane/wiki/.memvane-root
.memvane/compile/
.memvane/wiki/**/.*
```

Activation returns these paths in `gitignoreEntries`; include the recommendation when reporting the completed onboarding. Complete setup from a host session whose plugin version meets the prepared installation's requirements.

A project inside an already selected project cannot be onboarded as a separate nested install. An initial build may report `selected_route_unavailable`; explain that the parent project is already selected and use that project or a separate directory outside it. Multiple route records in one ancestor chain are refused as `ambiguous_route_records`.

The user asks in natural language; the actions below are internal maintenance steps of this skill, run in this order. Every action except `plan-fresh-wiki-origin` takes `--state-root "$STATE_ROOT"`, where a new install's state root is `~/.local/state/memvane/v2/installs/<install id>` with a fresh 32-hex install ID (any other new path refuses as `unsupported_state_root_creation`). Report each step's `status` (and `reason` on a refusal) before the next one.

1. `plan-fresh-wiki-origin` creates `.memvane/wiki` if absent and returns `review_required` with the plan's collections and a `proposalSha256`. Show the plan and ask for approval.
2. `review-index-provider --provider-dimension <n>` (read-only, optional `--provider-model-file`) returns `review_required` with the provider identity and its own `proposalSha256`. Show the runtime, model and worker identity.
3. `prepare-fresh-wiki-origin --install-id <id> --accepted-origin-sha256 <plan proposalSha256> --accepted-provider-sha256 <review proposalSha256> --provider-dimension <n>` runs only on the user's approval of both proposals and returns `initial_build_registered`. The initial build then runs in the background.
4. `index-build-status` reports the build `phase` and the latest bounded progress snapshot: stage, ingested cards and processed vector content sets. Counts can be `null` when no recent snapshot is available; do not infer zero. `wake` tells where the build stands in the background queue. Report the ingested cards together with it: `running` is a pass in progress; `waiting` runs after `retryInSeconds`, once the work in `ahead` is done. Name that work by kind and count (`laya-compile` is wiki generation, `laya-sync` is indexing) and say that a wiki generation already running (`ahead.running`) is waited for, not stopped. With `none` while the phase is not `ready`, run `index-build-rescan`. `unknown` means the queue could not be read. If `running` stays while the card count does not move, read the status again later: the note can outlive a stopped worker until the next one starts. During a large first index, finalize, activation or `restore-index-origin` of another project can answer `owner_busy`; nothing was changed, and the same step can simply run again a little later. Wait for `ready`, then finalize and activate. Ready means lexical search is available after activation; vector filling continues in the background. `index-origin-status` shows the install record.
5. `finalize-index-origin` returns `initial_build_finalized`, or `initial_build_pending` while a build pass is still needed.
6. `activate-index-origin --approve-index-origin-activation` selects the index for the project and returns `selected`. Run it only on the user's explicit activation request. After activation, the default wiki generator, MemVane's core function, turns changed project documents into wiki cards in the background.

   Before asking, read `~/.config/memvane/extractor-settings.json` if present. When `XDG_CONFIG_HOME` is absolute, read `$XDG_CONFIG_HOME/memvane/extractor-settings.json`. The generation CLI is the first valid choice in `phaseClis.generation`, `cli`, then `host`. For work queued by this session, `host` uses its CLI's default model. With no recorded host, `host` tries Codex, Claude Code, then Hermes, using each CLI's default model. Antigravity work needs an explicit generation CLI. A selected CLI uses the first valid model in `phaseModels.<cli>.generation`, `models.<cli>`, then its default. The lowest-cost defaults are `claude-haiku-5-5` for Claude Code and `gpt-6-luna` for Codex. For Hermes generation without an applicable model setting, MemVane passes the active profile's provider and model explicitly when it can use both, and Hermes uses its built-in defaults otherwise. The CLI stays isolated from the full user config.

   Give the wiki generation notice in one plain sentence in the activation approval question and add no other warning about it. For example, 「프로젝트를 활성화하면 기본 위키 생성기가 최저 비용 모델(gpt-6-luna)로 동작해. 활성화할까?」 For Hermes, name the model when known. Say “Hermes 프로필 모델” when the profile supplies the pair and its name is unavailable, or “Hermes 기본 모델” when Hermes chooses its default. For Antigravity work that needs a generation CLI selection, say so.

   Activation also authorizes this project's automatic learning: local training and evaluation, and gold labeling by the default teacher (see Local learning). Training and evaluation stay on this machine. For labeling, the edit text and the candidate cards' bodies of each captured case go to the host CLI of the session that produced the case (Claude Code or Codex, the same account and provider). Edits that Git or `skipPaths` excludes stay out of new captures. Tell the user the teacher can be turned off. `recover-index-origin` resumes an interrupted activation.
7. `restore-index-origin --approve-index-origin-restore` returns `restored` (abandoned or withdrawn) or `released`; run it only on the user's explicit request. `index-build-rescan` requests another build pass for an install that was never selected.

An interrupted onboarding step converges when the same step runs again. A raw tree over the sync scan bounds (4,096 files or 64 MB) refuses at prepare as `raw_scan_limit_exceeded`; report it before any build starts. When activation refuses as `initial_build_out_of_date` or `initial_build_head_changed`, run finalize again: it requests one more build pass (`initial_build_pending`) and, once the build is ready again, reseals the install so activation can proceed. Restore before activation abandons the prepared install so a new prepare with a new install id can start; after activation it withdraws the selection even after a selected write (`released`), so setup can onboard the project again. When SessionStart reports that this plugin cannot read the project's install record (a project pointer of a lower or unknown major), restore releases those project pointers without reading a state root, and a new plan then starts onboarding; a pointer of a newer major is never released. Restore never deletes the old install directory or its database. A build rescan is for an install that was never selected; a selected project refreshes through `update`.

Each linked git worktree reads its own published view of its wiki cards. The main checkout's sync publishes these views. Until a view is published, recall adds no context and reports `view_preparing`.

## Local learning

An activated project defaults to the local automatic-apply profile with the
default teacher. Existing profiles and explicit disabled settings are preserved.

The default teacher labels each captured edit case once, through the host CLI
of the session that produced it: Claude cases through `claude`, Codex cases
through `codex`, never the other host. It sends only the edit text and the
bodies of the case's candidate cards; it never reads or attaches source files.
It runs in the background learning worker, with the lowest-priced model the
bundled tier table allows, and with the host CLI's isolation options checked
before every call. When a host CLI is missing, has no allowed model or fails
its isolation check, that host's cases wait; recall, capture and local training
continue. SessionStart names a missing CLI, or a host labeling has paused for a
day, at most once a week per host and reason.

When the user asks to go back to the previous selection model (for example because recall got worse after a model was applied), first run `restore-previous-model --project "$PROJECT_ROOT" --plan`. It writes nothing: `rollback_planned` names the applied cycle, when it was applied and the artifact that would be restored; `nothing_to_restore` means the active model is not one an application put there (the base model); `already_restored` names the cycle a restore already undid. Show that to the user, and on their confirmation run `restore-previous-model --project "$PROJECT_ROOT"`. `restored` means the previous model is the active one again and the replaced candidate is never applied again; later candidates are judged against the restored model. Only the newest application is undone, one per request: after `restored`, do not send the request again to check it, run `--plan` instead (when the restored model was itself an applied one, a repeated request undoes that one too). `rollback_deferred` means a learning pass holds the application right now; ask again in a minute. `rollback_interrupted` or a stopped run is finished by repeating the same request or by the next background learning pass; it is never undone, and until it is finished the selection model is not used. `rollback_blocked` reports a reason and changes nothing. Never run it without the user's request.

When the user asks to stop sending cases to the teacher, run `teacher-off
--project "$PROJECT_ROOT"`; `teacher-on` turns it back on. The command writes
only the namespace switch `teacher-switch.json` and reports `teacher_off` or
`teacher_on` with `teacherOff` (the effective state; this switch is the only
way to turn the teacher off). While it
is off, a default local profile is not moved to the teacher, and an already
moved profile keeps its files while the teacher makes no calls. Capture,
recall and local training continue. The switch can be written before
onboarding finishes, and onboarding then uses the default local profile. If the managed learning
runtime is inactive, the selection is recorded and preparation resumes after it
is activated; a selected profile does not prove that training or model
replacement has occurred. Resource admission still applies.

When the user asks to turn off learning for this project, confirm the project
root, then set `contextLearning.capture`, `contextLearning.autoCycle` and
`sharedLearning.enabled` to `false` (adding a field the file lacks), preserving
the other settings. A `false` in the file wins over this machine's learning
profile. Report that learning is disabled. This
explicit request authorizes that settings edit.

To activate an already staged managed learning runtime, review the staged
generation executable and local model directory with the user. On explicit
approval run `activate-learning-runtime --learning-runtime-executable <absolute
venv python> --learning-model-dir <absolute model directory>
--approve-learning-runtime-activation`. The command records the selected
generation as `activated_pending_proof` after checking its files and identity.
The first training run or selector preparation performs the compatibility proof
under resource admission. If resources are unavailable, it retries later; if the
proof fails, the previous selection remains active and SessionStart reports the
failure. Runtime activation does not prepare a project's profile or selector.
When only the model directory moved, activate the same interpreter with the new
directory: selector maintenance then rebinds existing default profiles whose
approved model files are identical. Other model files are refused.

For an explicitly requested profile, run `plan-learning-profile --project "$PROJECT_ROOT" --learning-namespace "$APPROVED_NAMESPACE" --learning-choice local-auto-apply --learning-migration new --learning-expires-at-unix-ms "$REVIEWED_EXPIRY"`. Explain the choices in natural language: local learning plus validated candidate application, staged local learning only (`local-staged`), or disabled (`off`). A profile requires an already prepared private namespace, local runtime/model and inference identity, and a separate current train/evaluate execution grant. Missing preparation or corpus authorization remains review-required; do not create a grant, import data, download weights or call a teacher to satisfy it. Use `preserve` migration for an existing learning configuration; never switch to `new` to escape existing false choices. Show the proposal's actual settings changes, project/source/cohort and runtime/model scope, resource/batch/disk limits, expiry and application authority.

For a manually proposed profile, use `activate-learning-profile` only on acceptance of that exact proposal, with identical options plus `--accepted-learning-profile` equal to its `proposalSha256`. An interrupted profile activation resumes with the identical accepted options; changed scope/expiry/settings require review. Report selected, waiting, deferred, blocked, staged and applied states separately. A selected profile is not evidence that real training, model replacement or host-hook operation passed.

Background maintenance moves a default local profile to the default teacher profile in one recorded change. If that change stops partway, learning and the selection model stay paused and SessionStart says to ask this skill to recover the learning setup. On that request, first run `restore-teacher-enable --project "$PROJECT_ROOT" --plan` (read-only) and show each target's state (`old`, `new` or `other`). Run `restore-teacher-enable --project "$PROJECT_ROOT"` only on the user's explicit approval: it writes the saved previous bytes back to every target, removes the change record and reports `restored` with `changesApplied`. It leaves no off switch, so a later maintenance pass tries the change again unless the teacher is turned off.

`.memvane/settings.json` is committed, so MemVane keeps this machine's learning values (namespace root, profile, application and Selector choices) in the install state and reads them together with the file. A file written by an earlier release can still hold those values; they keep working. Removal applies only to the explicit learning namespace that a learning setup made for this project; a default (onboarding) namespace keeps its root in the file, because that root is what carries it to a later install. When the user asks to remove them from the file, run `strip-learning-settings --project "$PROJECT_ROOT"` (read-only): `review_required` lists the keys in `removes` with `settingsSha256`, `current` means nothing to remove. Run `strip-learning-settings --project "$PROJECT_ROOT" --settings-sha256 <that settingsSha256>` only on the user's approval of that list; `stripped` reports the one write, and `stripped_unverified` means the file was replaced but its sync or read-back check failed (report it as applied and unverified). A `rejected` reason means nothing changed: the given hash is not 64 lowercase hex digits (`strip_settings_sha256_invalid`), the file changed since review (`strip_settings_changed`), the profile is a default namespace whose root stays (`strip_default_namespace_kept`; nothing to do), the profile is mid-activation or changed since review (`strip_profile_changing`; retry later), the project's install route changed or is being restored (`strip_route_changed`, `strip_route_busy`; retry later), a host install changed while it was checked (`strip_hosts_changed`; review again), this machine has no matching local learning profile in the explicit namespace or the one the selected install records (`strip_local_learning_missing`), removing would change the effective settings (`strip_effective_changed`), a learning renewal or teacher change is still recorded (`strip_intent_pending`), an installed Claude, Codex or Hermes MemVane bundle does not read machine-local learning values (`strip_older_host_installed`; update it first), the host installs cannot be read now (`strip_host_inventory_unavailable`), the settings file is not valid (`strip_settings_invalid`), or the command is not running from the installed plugin (`live_write_requires_plugin_cache`).

`update` refreshes an already selected index; it does not replace this setup flow. Never activate a teacher, private checkpoint, or operating plugin hook as a side effect of preparing a runtime.

For updates, execution-only provider or worker changes are reattested by the background sync owner (and during `finalize-index-origin` or `activate-index-origin` for prepared installs) while retaining the existing index. If the embedding identity changes or cannot be verified (`initial_build_provider_changed` during in-progress onboarding, or `provider_identity_changed` on a selected install), restore and onboard again.
