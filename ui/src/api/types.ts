// Phase 1 REST/SSE payload contract of the local web dashboard
// (docs/design-local-web-ui.md §6). The backend DTO golden JSON matches these
// shapes; every state enum is a closed union so an unknown value is a type error.

/** 32 lowercase hex characters: the install state root key. */
export type InstallId = string;
/** `<installId>` for a main checkout, `<installId>:<wtHash12>` for a linked worktree. */
export type TargetId = string;
/** ISO-8601 timestamp as the server wrote it. */
export type IsoTime = string;

export type HostName = 'claude' | 'codex' | 'hermes' | 'gemini';
export type SloVerdict = 'ok' | 'over' | 'no-data';

export interface SloBreach {
  line: string;
  n?: number | null;
  [metric: string]: unknown;
}
export type TabId = 'overview' | 'wiki' | 'recall' | 'runtime' | 'settings';

export interface ApiErrorBody {
  error: string;
  code: string;
}

// ---------------------------------------------------------------- session

export interface UiPreferences {
  schema: string;
  autoOpenOnSessionStart: boolean;
  autoOpenScope: 'onboarded_sessions';
  idleShutdownMinutes: number;
  autoOpenCooldownMinutes: number;
  reconnectGraceSeconds: number;
  readOnlyDefault: boolean;
  feedbackCommentsEnabled?: boolean;
}

export type ReadOnlyReason = 'dev_checkout' | 'cli_flag' | 'preference';

export interface SessionMeta {
  bundleVersion: string;
  latestInstalledVersion?: string | null;
  activeClients: number;
  /** True when the server runs from an installed plugin cache, false for a development checkout. */
  isInstalledPluginCache: boolean;
  readOnly: boolean;
  readOnlyReason?: ReadOnlyReason | null;
  idleSecondsRemaining: number | null;
  preferences: UiPreferences;
}

export interface AuthExchangeResponse {
  ok: true;
  upgradeProof?: string;
}

// ---------------------------------------------------------------- overview

export type SnapshotState = 'complete' | 'stale' | 'absent' | 'busy' | 'recovery_required';

export interface CardCounts {
  verified: number;
  generated: number;
  discarded?: number;
  pending: number;
}

/** `<name>`, `detached@<short7>`, `non-git` or `unknown` (`<gitdir>/HEAD` of the nearest `.git` at or above the root). */
export type BranchLabel = string;

/**
 * Checkout state from the registry row and the route proof: `ready` (active, proved),
 * `view_preparing` (cold worktree view), `proof_failed` (root present, route re-proof failed),
 * `unreadable` (active row whose root cannot be observed, e.g. permission denied),
 * `path_missing` (`missing_pending`, `detached/missing`, or an active row whose root is gone),
 * `released` (`detached/released`, `detached/withdrawn`), `moved` (`detached/root_moved`),
 * `conflict` (two installs claim the root), `unknown` (any other registry status/reason).
 */
export type CheckoutViewState =
  | 'ready'
  | 'view_preparing'
  | 'proof_failed'
  | 'unreadable'
  | 'unknown'
  | 'path_missing'
  | 'released'
  | 'moved'
  | 'conflict';

interface CheckoutNodeBase {
  targetId: TargetId;
  installId: InstallId;
  name: string;
  displayRoot: string;
  /** `unknown` for a row that is not active or whose root is gone. */
  branch: BranchLabel;
  viewState: CheckoutViewState;
  /**
   * `proof_failed`: reason code of the failed route proof; `unreadable`: errno name;
   * `unknown`: the registry's `<status>/<reason>`; else null.
   */
  stateReason: string | null;
  hosts: HostName[];
  cards: CardCounts;
  /** Last published `wake.sync`, or null when none was seen. */
  lastSyncAt: IsoTime | null;
  recalls24h: number;
  p50Ms: number | null;
  p95Ms: number | null;
  slo: SloVerdict;
}

/** The lint of a main checkout; null when the lint is off, `unavailable` when its state could not be read. */
export type WikiLintState = WikiLint | {unavailable: true; checkedAt?: never} | null;

/** The last deterministic wiki lint; the counts are null before the first finished one. */
export interface WikiLint {
  missingRelated: number | null;
  ambiguousRelated: number | null;
  duplicatePairs: number | null;
  unreadable: number | null;
  checkedAt: IsoTime | null;
  interrupted: boolean;
}

export interface MainCheckoutNode extends CheckoutNodeBase {
  kind: 'main';
  /** Absent when the install is unproved; null when the lint is off. */
  wikiLint?: WikiLintState;
  /** Registry observation, with the UTC grace threshold when the first sighting is known. */
  pathLoss?: {status: 'pending'; recheckAt: IsoTime | null} | {status: 'detached'};
  indexCleanup?:
    | {state: 'unavailable'}
    | {state: 'observing' | 'preserved' | 'interrupted'; reason: string | null}
    | {state: 'scheduled'; reason: string | null; eligibleAt: IsoTime | null}
    | {
      state: 'completed'; reason: string | null; completedAt: IsoTime | null;
      vectorCache?: 'not_checked' | 'absent' | 'preserved' | 'removed';
    };
}

export type WikiExtractorCli = 'claude' | 'codex' | 'hermes';
export type WikiExtractorCliChoice = 'host' | WikiExtractorCli;
export type TeacherModelHost = 'claude' | 'codex';
export type TeacherEffort = WikiExtractorEffort;
export interface TeacherHostSettings {
  model: string | null;
  options: string[];
  effort: TeacherEffort;
  defaultEffort: TeacherEffort;
  effortOptions: TeacherEffort[];
}
export type TeacherModelSettings = Record<TeacherModelHost, TeacherHostSettings>;
export type SearchNeedGlobalMode = 'on' | 'shadow' | 'off';

export interface SearchNeedSettings {
  mode: SearchNeedGlobalMode;
  defaultMode: SearchNeedGlobalMode;
  envOverride: SearchNeedGlobalMode | null;
}

export type SearchNeedMode = 'observe' | 'apply';
export type SearchNeedDecision = 'search' | 'skip' | 'shadow_skip' | 'unavailable';

export interface SearchNeedResult {
  mode: SearchNeedMode;
  decision: SearchNeedDecision;
  rule: string;
  terms: number;
  span: string | null;
  atoms: number;
  hit: number;
  rare: number;
  truncated: boolean;
  probeMs: number | null;
  score: number | null;
}
export type WikiExtractorPhase = 'generation' | 'verify' | 'semanticDedup';
export type WikiExtractorEffort = 'low' | 'medium' | 'high' | 'xhigh';

export interface WikiExtractorCliSetting {
  cli: WikiExtractorCliChoice;
  phase: WikiExtractorPhase;
}

export interface WikiExtractorModelSetting {
  cli: WikiExtractorCli;
  model: string | null;
  phase?: WikiExtractorPhase;
}

export interface WikiExtractorEffortSetting {
  cli: WikiExtractorCli;
  phase: WikiExtractorPhase;
  effort: WikiExtractorEffort;
}

export interface WikiExtractorModelCatalog {
  models: {id: string; label: string}[];
  status: 'available' | 'unavailable';
  activeProvider?: string;
}

export interface WikiExtractorSettings {
  cli: WikiExtractorCliChoice;
  phaseClis?: Record<WikiExtractorPhase, WikiExtractorCliChoice>;
  backgroundDedupCli?: WikiExtractorCliChoice;
  installedClis?: WikiExtractorCli[];
  models: Record<WikiExtractorCli, string | null>;
  phaseModels?: Partial<Record<WikiExtractorCli, Partial<Record<WikiExtractorPhase, string | null>>>>;
  defaultModels: Record<WikiExtractorCli, string | null>;
  reasoningEffort: Record<WikiExtractorCli, Record<WikiExtractorPhase, WikiExtractorEffort>>;
}

export interface LinkedWorktreeNode extends CheckoutNodeBase {
  kind: 'worktree';
  parentTargetId: TargetId;
  /** Points to the main installation's store when its path loss or cleanup is shown. */
  sharedIndex?: true;
}

export type WorktreeNode = MainCheckoutNode | LinkedWorktreeNode;

export interface ProjectGroup {
  installId: InstallId;
  main: MainCheckoutNode;
  worktrees: LinkedWorktreeNode[];
}

export type AlertSeverity = 'info' | 'warn' | 'error';

export type AlertScope =
  | {kind: 'global'}
  | {kind: 'install'; installId: InstallId}
  | {kind: 'target'; targetId: TargetId};

export interface AlertBannerItem {
  /**
   * Machine code, e.g. `needs_extractor`, `laya_vector_selected_provider_start_failed`,
   * `view_preparing` (one row per linked worktree the last rescan found preparing, `target` scope),
   * `view_preparing_unchecked` (an install's view-preparing recalls with no standing rescan result),
   * `view_check_partial` (the last rescan reached N of the linked worktrees),
   * `laya_vector_resource_deferred` (recalls that used keyword search under machine load; `warn` only in bursts).
   */
  code: string;
  severity: AlertSeverity;
  scope: AlertScope;
  /** A sentence for people; for the codes in AlertBanner's `SERVER_WORDED` it is the whole notice. */
  message: string;
  /** Seconds until an automatic retry (e.g. `attestation_invalid` re-proof), when one is scheduled. */
  retryInSeconds: number | null;
}

export interface InstallSummary {
  installId: InstallId;
  projectName: string;
  recalls24h: number;
  p50Ms: number | null;
  p95Ms: number | null;
  slo: SloVerdict;
  sloExceeded?: SloBreach[];
  errors24h: number;
  lastErrorAt: IsoTime | null;
}

export interface SnapshotMeta {
  state: SnapshotState;
  truncated: boolean;
  maxRows: number;
  lastReconcileAt: IsoTime | null;
}

export interface OverviewResponse {
  generatedAt: IsoTime;
  snapshot: SnapshotMeta;
  projects: ProjectGroup[];
  installs: InstallSummary[];
  alerts: AlertBannerItem[];
  /** Metadata only; `diagnostic.part` details load through the errors endpoint. */
  recentErrors: ErrorEventItem[];
}

// ---------------------------------------------------------------- events

export type RecallOutcome = 'served' | 'empty' | 'refused';
export type SemanticStatus = 'complete' | 'partial' | 'lexical_only' | 'provider_absent' | 'skipped';

export interface RecallStageTimings {
  pinMs: number | null;
  lexicalMs: number | null;
  stillCurrentMs: number | null;
  checkoutMs: number | null;
  queryEmbeddingMs: number | null;
  semanticMs: number | null;
  selectorResidentSeconds: number | null;
  sourceCurrentnessMs: number | null;
  sourceCurrentnessDropped: number | null;
  sourceRevisionAbsent: number | null;
  sourceRevisionChanged: number | null;
  sourceRevisionUnverified: number | null;
  sourceRevisionOverBudget: number | null;
  sourceRevisionTooLarge: number | null;
  sourceRevisionTotalTooLarge: number | null;
  sourceRevisionHookDeadline: number | null;
}

export interface InjectedCard {
  path: string;
  sha: string;
}

export interface RecallEventItem {
  ts: IsoTime;
  event: 'recall' | 'recall.edit';
  installId: InstallId;
  targetId: TargetId | null;
  host: HostName;
  session: string;
  outcome: RecallOutcome;
  reason: string;
  notes: string[];
  semantic: SemanticStatus | null;
  needMode?: string | null;
  needDecision?: SearchNeedDecision | string | null;
  needRule?: string | null;
  vectorCoveredMembers: number | null;
  vectorEligibleMembers: number | null;
  degraded: ('worktree' | 'reader_endpoint' | 'preview')[];
  cards: InjectedCard[];
  prompt: {sha256: string; chars: number};
  editRequestId?: string | null;
  timings: RecallStageTimings;
  totalMs: number | null;
}

export interface RecallEditInput {
  text: string;
  truncated: boolean;
}

export interface RecallsResponse {
  installId: InstallId;
  hours: number;
  items: RecallEventItem[];
}

export interface ErrorEventItem {
  ts: IsoTime;
  installId: InstallId;
  targetId: TargetId | null;
  host: HostName | null;
  event: string;
  reason: string;
  /** Diagnostic id whose parts the details request reassembles; null when the event has none. */
  diagId: string | null;
  /** Present only in a `details=1` response. */
  detail?: string;
}

export interface ErrorsResponse {
  installId: InstallId;
  hours: number;
  details: boolean;
  items: ErrorEventItem[];
}

// ---------------------------------------------------------------- wiki

export type WikiCardStatus = 'verified' | 'generated' | 'discarded';
export type WikiListFilter =
  | 'all'
  | 'verified'
  | 'generated'
  | 'pending'
  | 'stale'
  | 'hidden'
  | 'over_budget'
  | 'discarded';

export type WikiStaleReason = 'source_deleted' | 'source_changed';

export interface WikiCardMeta {
  rel: string;
  title: string;
  status: WikiCardStatus;
  tokens: number;
  overBudget: boolean;
  stale: boolean;
  /** Why a stale card is stale: a source file is gone, or a source's bytes changed. */
  staleReason: WikiStaleReason | null;
  hidden: boolean;
  updatedAt: IsoTime | null;
  /** Latest verify verdict (`pass`·`fail`·`inconclusive`) of the card's revision-matched ledger rows, when one exists. */
  verifyVerdict: string | null;
  verifyResult: string | null;
  /** State of the card's revision-matched verify job row (`queued`·`claimed`·`deferred`·`done`·`dropped`). */
  verifyJobState: string | null;
  /** Reason code on the revision-matched verify job row (e.g. `engines_cooling`, `kept`, `verified`). */
  verifyJobReason?: string | null;
}

export interface WikiRecheckPlan {
  planId: string;
  eligible: number;
  excluded: Record<string, number>;
  regularMax: number;
  retryMax: number;
  regenerationExtractMax: number;
  regenerationFirstReviewMax: number;
  states: Record<string, number>;
}

export interface WikiPipelineStatus {
  recheckPlan?: WikiRecheckPlan;
  compileQueued: number;
  compileClaimed: number;
  compileDeferred: number;
  compileCapacityHeld: number;
  verifyQueued: number;
  verifyClaimed: number;
  verifyDeferred: number;
  verifyDone: number;
  verifyDropped: number;
  inboxPending: number;
  retiredCount: number;
  retiredArchiveCount?: number;
  retiredUnconfirmedCount?: number;
}

export interface WikiDedupStatus {
  queued: number;
  claimed: number;
  done: number;
  merged: number;
  keptSeparate: number;
  cooling: boolean;
  coolingEngines: string[];
}

export interface WikiLedgerSummary {
  compileJobs: number;
  verifyJobs: number;
  publishTxns: number;
  refreshEvents: number;
  dedupPairs: number;
  /** A 1.x project whose verify queue has not been imported into the wiki ledger yet. */
  v1PendingMigration: boolean;
  v1VerifyQueueCount: number;
}

export interface WikiVerifyOutcome {
  verdict: string | null;
  result: string | null;
  reasons: string[];
  engine: string | null;
  ts: IsoTime | null;
  jobState: string | null;
  jobReason: string | null;
  inconclusiveReasonClass?: string;
  autoReverifyState?: string | null;
  autoReverifyReason?: string | null;
}

export type WikiCardActionKind = 'reverify' | 'recompile';

export interface WikiCardActionPreview {
  status: 'preview';
  action: WikiCardActionKind;
  targetId: TargetId;
  rel: string;
  targetPath: string;
  cardStatus: WikiCardStatus;
  staleReason: WikiStaleReason | null;
  verifyOutcome: WikiVerifyOutcome | null;
  cardSha256: string;
  previewSha256: string;
  warning?: string | null;
}

export interface WikiCardActionApplyResponse {
  status: 'queued';
  reason: string | null;
  targetId: TargetId;
  rel: string;
  targetPath: string;
  engine: string | null;
  wake: unknown;
}

export interface WikiGeneratedSummary {
  total: number;
  reverifyEligible: number;
  recompileEligible: number;
  openJobs: number;
  sourceDeleted: number;
  unactionable: number;
  queuedJobs?: number;
  runningJobs?: number;
  deferredJobs?: number;
  publishHeld?: number;
  verdictFailed?: number;
  verdictInconclusive?: number;
  verdictPassedMismatch?: number;
  haltedJobs?: number;
  legacyUnverified?: number;
  awaitingQueue?: number;
  staleSourceChanged?: number;
  skippedHidden?: number;
}

export interface WikiBulkActionPreview {
  status: 'preview';
  action: WikiCardActionKind;
  targetId: TargetId;
  count: number;
  sampleRels: string[];
  previewSha256: string;
}

export interface WikiBulkActionApplyResponse {
  status: 'queued' | 'noop';
  action: WikiCardActionKind;
  targetId: TargetId;
  queued: number;
  alreadyQueued: number;
  rejected: number;
  rejectedReasons: Record<string, number>;
  remaining?: number;
  wake: unknown;
}

export interface WikiPublicationUsage {
  members: number;
  bytes: number;
  totalMembers: number;
  totalBytes: number;
  unselectedMembers: number;
  unselectedBytes: number;
  maxMembers: number;
  maxBytes: number;
}

export interface WikiListResponse {
  targetId: TargetId;
  /** Linked worktrees read compile/backfill ledgers from their main checkout. */
  ledgerFrom: TargetId;
  cards: WikiCardMeta[];
  truncated: boolean;
  ledger: WikiLedgerSummary;
  generatedSummary?: WikiGeneratedSummary;
  pipelineStatus?: WikiPipelineStatus;
  publicationUsage?: WikiPublicationUsage | null;
  dedupStatus?: WikiDedupStatus;
  retiredCount?: number;
  retiredArchiveCount?: number;
  retiredUnconfirmedCount?: number;
}

export interface SourceSpan {
  path: string;
  startLine: number;
  endLine: number;
}

export type WikiBlock =
  | {kind: 'auto'; markdown: string}
  | {kind: 'manual'; markdown: string};

export interface WikiCardDetail {
  targetId: TargetId;
  rel: string;
  frontmatter: {
    status: WikiCardStatus;
    createdBy: string | null;
    sourceRevisions: Record<string, string>;
    sourceSpans: SourceSpan[];
    /** `rel` is null unless the entry names exactly one card. */
    related: {name: string; rel: string | null}[];
    aliases: string[];
  };
  blocks: WikiBlock[];
  stale: boolean;
  staleReason: WikiStaleReason | null;
  verifyOutcome: WikiVerifyOutcome | null;
  legacyReverifyEligible?: boolean;
}

export interface WikiSourceResponse {
  targetId: TargetId;
  rel: string;
  lines: string[];
  highlights: {startLine: number; endLine: number}[];
  truncated: boolean;
}

// ---------------------------------------------------------------- query playground

export interface LexicalRow {
  path: string;
  blob: string;
  score: number;
  rank: number;
}

export interface SemanticRow {
  path: string;
  blob: string;
  cosine: number;
  rank: number;
}

export interface FusedRow {
  path: string;
  blob: string;
  rrfScore: number;
  rank: number;
}

export interface SelectorDecision {
  path: string;
  picked: boolean;
  reason: string;
}

export interface SelectorResult {
  ran: boolean;
  reason: string | null;
  checkpoint: string | null;
  final: InjectedCard[];
  decisions: SelectorDecision[];
}

export interface DryRunRecallResponse {
  route: string;
  linked: boolean;
  outcome: RecallOutcome;
  reason: string;
  generation: string | null;
  lexicalLists: {query: string; rows: LexicalRow[]}[];
  semanticList: SemanticRow[] | null;
  fusedList: FusedRow[];
  selectorResult: SelectorResult;
  semanticStatus: SemanticStatus | string | null;
  vectorCoveredMembers: number | null;
  vectorEligibleMembers: number | null;
  fallbackReason: string | null;
  searchNeed: SearchNeedResult | null;
  notes: string[];
  timings: Record<string, number>;
}

// ---------------------------------------------------------------- runtime & learning

export type WakeState = 'running' | 'waiting' | 'deferred_for_resources';

export interface WakeQueueItem {
  kind: string;
  /** User-language label, e.g. `색인 동기화 (laya-sync)`. */
  label: string;
  installId: InstallId | null;
  projectName: string | null;
  state: WakeState;
  attempt: number;
  dueAt: IsoTime | null;
  deferrals: number;
}

export interface SharedWorkerState {
  socket: string;
  running: boolean;
  pid: number | null;
  bundleVersion: string | null;
  accelerator: string | null;
}

export interface ProviderProofState {
  installId: InstallId;
  projectName: string;
  modelId: string | null;
  state: 'proved' | 'attestation_invalid' | 'unavailable';
  reproofInSeconds: number | null;
}

export interface DiskUsageItem {
  label: string;
  bytes: number;
}

export interface GlobalSelectorPolicy {
  minFreshGold: number;
  checkIntervalSeconds: number;
  idleRequired: boolean;
}

export interface GlobalSelectorPointer {
  scope: 'global';
  cycle_id: string;
  artifact_sha256: string;
  schema_version: number;
  model_input_view: string;
  completedAt: IsoTime;
  completedDate: string | null;
  displayName: string;
  contributingProjects: string[];
  caseCount: number;
}

export interface GlobalSelectorPending {
  phase: string;
  cycle_id: string;
  completedAt?: IsoTime | null;
  completedDate?: string | null;
  displayName?: string | null;
}

export interface GlobalSelectorSchedule {
  checkIntervalSeconds: number;
  lastCheckAt: IsoTime | null;
  nextCheckAt: IsoTime | null;
  lastTrainedAt: IsoTime | null;
}

export interface GlobalSelectorCycle {
  cycleId: string;
  status: string;
  startedAt: IsoTime | null;
  finishedAt: IsoTime | null;
  completedAt: IsoTime | null;
  completedDate: string | null;
  displayName: string | null;
}

export interface GlobalSelectorState {
  status: 'read' | 'absent' | 'unreadable';
  scope: 'global';
  policy: GlobalSelectorPolicy;
  active: GlobalSelectorPointer | null;
  pending: GlobalSelectorPending | null;
  schedule: GlobalSelectorSchedule | null;
  recentCycles: GlobalSelectorCycle[];
  currentJob?: {cycleId: string; status: string; retryAt: IsoTime | null; blockedReason?: string | null;
    resumeAt?: IsoTime | null} | null;
  error?: string;
}

export interface RuntimeResponse {
  sharedWorkers: SharedWorkerState[];
  proofs: ProviderProofState[];
  wakes: WakeQueueItem[];
  wakesObserved: boolean;
  disk: DiskUsageItem[];
  globalSelector?: GlobalSelectorState | null;
}

export interface WakeResources {
  sampledAt: string;
  memory: {availableMib: number | null; minAvailableMib: number};
  cpu: {loadPerCore: number | null; maxLoadPerCore: number};
  pressure: {
    kind: 'macos' | 'linux';
    percent: number | null;
    limitPercent: number;
    level: 'normal' | 'warning' | 'critical' | null;
    ready: boolean | null;
  } | null;
  ready: boolean | null;
}

export interface PromotionGate {
  code: 'candidateTrain' | 'candidateEval' | 'candidateEvalNonEmpty' | 'candidateEvalEmpty';
  current: number | null;
  required: number;
}

export interface SelectorTrainingProgress {
  cycleId: string;
  completedGroups: number;
  totalGroups: number;
}

export interface SelectorTrainingHistory {
  cycleId: string;
  status: 'trained' | 'evaluated' | 'applied' | 'failed' | 'rejected';
  at: string | null;
  trainCases: number | null;
}

export interface SelectorModel {
  id: string;
  exactRate: number | null;
  microF1: number | null;
  cases: number | null;
  scoreKind: 'operating' | 'evaluation' | null;
  available?: boolean;
}

export interface SelectorModels {
  status: string;
  activeId: string | null;
  choices: SelectorModel[];
  revision: string | null;
}

export interface LearningCaptureSummary {
  windowDays: number;
  stored: number;
  editViewDiverged: number;
  viewPreparing: number;
  throttled: number;
  outsideProject: number;
  shortEdit: number;
  dotPath: number;
  otherSkipped: number;
}

export type SelectorScope = 'global' | 'project' | 'disabled';
export type LearningProfileKind = 'default-teacher' | 'default-local' | 'synthetic' | 'explicit';

export interface LearningResponse {
  installId: InstallId;
  checkpoint: string | null;
  projectCheckpoint?: string | null;
  effectivePointer?: Record<string, unknown> | null;
  globalSelector?: GlobalSelectorState | null;
  profileKind?: LearningProfileKind | null;
  selectorScope?: SelectorScope;
  selectorReason?: string | null;
  manualSelectionAllowed?: boolean;
  gates: PromotionGate[];
  goldCases: number | null;
  trainingProgress: SelectorTrainingProgress | null;
  trainingHistory: SelectorTrainingHistory[] | null;
  caseRows: number;
  caseRowsCap: number;
  metrics: {exactRate: number | null; microF1: number | null; rankExactRate: number | null};
  teacher: {host: HostName; callsToday: number; queued?: number; waitingReason: string | null}[];
  teacherEnabled?: boolean;
  captureSummary?: LearningCaptureSummary | null;
  learningEventCoverage?: {teacher24hPartial: boolean; capture7dPartial: boolean};
}

// ---------------------------------------------------------------- Phase 2 control actions

export interface SyncActionResponse {
  status: 'queued' | 'fixture_skipped';
  targetId: TargetId;
  installId: InstallId;
  kind: string;
  wake: unknown;
}

export interface ProjectMinimalSettings {
  name: string;
  skipPaths: string[];
  diagnostics: boolean | null;
}

export interface ProjectSettingsState {
  targetId: TargetId;
  installId: InstallId;
  minimal: boolean;
  editable: boolean;
  settings: ProjectMinimalSettings;
  hasLearningBlocks: boolean;
  hasLocalLearning: boolean;
  rawKeys: string[];
  skipPathIssues?: {line: number; reason: string; scope: string | null}[];
  skipPathsUncertain?: number;
  wikiDiscovery?: {
    mode?: string; state?: string; reason?: string; cursorReason?: string; cursorWrite?: string; cursorArchive?: string;
    rediscoveredRevisions?: number; receiptHits?: number; workerFreeKeys?: number; pendingRevisions?: number;
  } | null;
}

export interface ProjectSettingsPreview {
  status: 'preview';
  targetId: TargetId;
  installId: InstallId;
  current: ProjectMinimalSettings;
  proposed: ProjectMinimalSettings;
  changes: {
    skipPathsOrderChanged?: boolean;
    skipPathsAdded: string[];
    skipPathsRemoved: string[];
    diagnosticsChanged: boolean;
  };
  hiddenCards: string[];
  hiddenCardsTotal: number;
  unhiddenCards: string[];
  unhiddenCardsTotal: number;
  unhiddenCardsBytes?: number;
  visibilityCountsTruncated?: boolean;
  wikiCapacity?: Omit<WikiPublicationUsage, 'maxMembers' | 'maxBytes'>;
  maxWikiBytes?: number;
  previewSha256: string;
}

export type CleanupScope = 'default' | 'index_runtime';

export interface CleanupPreviewResponse {
  scope: CleanupScope;
  previewSha256: string | null;
  removableCount: number;
  reclaimableBytes: number;
  result: Record<string, unknown>;
}

export interface CleanupApplyResponse {
  scope: CleanupScope;
  result: Record<string, unknown>;
}

export type WikiTrashRowState =
  | 'empty' | 'ready' | 'skipped' | 'blocked' | 'deferred' | 'refresh_required' | 'refresh_failed';

export interface WikiTrashProjectRow {
  targetId: TargetId;
  name: string;
  state: WikiTrashRowState;
  reason: string | null;
  detail?: string | null;
  cards: number;
  archives: number;
  bytes: number;
  remaining: number;
  intentPending: number;
  skippedCards: number;
  retryable?: boolean;
  refreshFailure?: {host: string; reason: string};
}

export interface WikiTrashPreview {
  status: 'preview';
  previewSha256: string | null;
  projects: WikiTrashProjectRow[];
  totals: {cards: number; archives: number; bytes: number; remaining: number};
  needsInventoryRefresh: boolean;
  refreshRunning: boolean;
  partial: boolean;
}

export interface WikiTrashApplyResponse {
  status: 'done' | 'partial';
  deletedCards: number;
  deletedArchives: number;
  skippedChanged: number;
  skippedFiles: number;
  remainingFiles: number;
  durabilityErrors: number;
  skippedProjects: {targetId: TargetId; reason: string}[];
  deferredProjects: {targetId: TargetId; reason: string}[];
}

export interface TeacherActionPreview {
  status: 'preview';
  installId: InstallId;
  currentEnabled: boolean;
  targetEnabled: boolean;
  previewSha256: string;
}

export interface RollbackActionPreview {
  status: 'preview';
  installId: InstallId;
  plan: Record<string, unknown>;
  previewSha256: string;
}

export interface RestoreActionPreview {
  status: 'preview';
  targetId: TargetId;
  installId: InstallId;
  projectRoot: string;
  stateRoot: string;
  previewSha256: string;
}

// ---------------------------------------------------------------- UI comments

export type UiCommentStatus = 'open' | 'resolved';

export interface UiCommentElement {
  selector: string;
  tag: string;
  ariaLabel: string | null;
  textSnippet: string | null;
}

export interface UiCommentContext {
  tab: TabId | null;
  routeHash: string | null;
  targetId: TargetId | null;
  projectName: string | null;
  checkoutKind: 'main' | 'worktree' | null;
  branch: string | null;
  bundleVersion: string | null;
  element: UiCommentElement | null;
}

export interface UiComment {
  id: string;
  status: UiCommentStatus;
  body: string;
  createdAt: IsoTime;
  updatedAt: IsoTime;
  context: UiCommentContext;
}

export interface UiCommentsResponse {
  comments: UiComment[];
  openCount: number;
  resolvedCount: number;
}

// ---------------------------------------------------------------- SSE

export type DrainReason = 'bundle_upgraded' | 'bundle_uninstalled' | 'user_stop' | 'idle';

export type SseEvent =
  | {type: 'heartbeat'; data: {ts: IsoTime; activeClients: number; idleSecondsRemaining: number | null}}
  | {type: 'session_started'; data: {targetId: TargetId | null; installId: InstallId | null; host: HostName | null; ts: IsoTime}}
  | {type: 'events_updated'; data: {installIds: InstallId[]}}
  | {type: 'runtime_updated'; data: {ts: IsoTime}}
  | {type: 'bundle_update_available'; data: {installedVersion: string}}
  | {type: 'comments_updated'; data: {ts: IsoTime}}
  | {type: 'server_draining'; data: {reason: DrainReason}};

export type SseEventType = SseEvent['type'];
