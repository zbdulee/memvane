// Same-origin JSON client. Every /api/* request carries `X-MemVane-UI: 1`
// (the server's CSRF header gate) and the HttpOnly session cookie.

import type {
  ApiErrorBody,
  AuthExchangeResponse,
  CleanupApplyResponse,
  CleanupPreviewResponse,
  CleanupScope,
  DiskUsageItem,
  DryRunRecallResponse,
  ErrorsResponse,
  HostName,
  InstallId,
  LearningResponse,
  OnboardingPreviewResponse,
  OnboardingStepResult,
  OverviewResponse,
  ProjectSettingsPreview,
  ProjectSettingsState,
  RecallEditInput,
  RecallOutcome,
  RecallsResponse,
  RestoreActionPreview,
  RollbackActionPreview,
  RuntimeResponse,
  SearchNeedGlobalMode,
  SearchNeedMode,
  SearchNeedSettings,
  SelectorModels,
  SessionMeta,
  SyncActionResponse,
  TabId,
  TargetId,
  TeacherActionPreview,
  TeacherEffort,
  TeacherModelHost,
  TeacherModelSettings,
  UiComment,
  UiCommentContext,
  UiCommentsResponse,
  UiCommentStatus,
  UiPreferences,
  WakeResources,
  WikiBulkActionApplyResponse,
  WikiBulkActionPreview,
  WikiCardActionApplyResponse,
  WikiCardActionPreview,
  WikiCardDetail,
  WikiExtractorCli,
  WikiExtractorCliSetting,
  WikiExtractorEffortSetting,
  WikiExtractorModelCatalog,
  WikiExtractorModelSetting,
  WikiExtractorSettings,
  WikiListFilter,
  WikiListResponse,
  WikiSourceResponse,
  WikiTrashApplyResponse,
  WikiTrashPreview,
} from './types';

export const UI_HEADER = 'X-MemVane-UI';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

function isErrorBody(value: unknown): value is ApiErrorBody {
  return typeof value === 'object' && value !== null
    && typeof (value as {code?: unknown}).code === 'string'
    && typeof (value as {error?: unknown}).error === 'string';
}

export function uiHeaders(extra?: Record<string, string>): Headers {
  const headers = new Headers(extra);
  headers.set(UI_HEADER, '1');
  return headers;
}

export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  if (!path.startsWith('/api/')) throw new Error(`not an API path: ${path}`);
  const headers = new Headers(init.headers);
  headers.set(UI_HEADER, '1');
  return fetch(path, {...init, headers, credentials: 'same-origin', cache: 'no-store'});
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await apiFetch(path, init);
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    if (isErrorBody(body)) throw new ApiError(response.status, body.code, body.error);
    throw new ApiError(response.status, `http_${response.status}`, `HTTP ${response.status}`);
  }
  return body as T;
}

function postJson<T>(path: string, payload: unknown): Promise<T> {
  return requestJson<T>(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
}

function putJson<T>(path: string, payload: unknown): Promise<T> {
  return requestJson<T>(path, {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
}

const INSTALL_ID = /^[0-9a-f]{32}$/;
const TARGET_ID = /^[0-9a-f]{32}(:[0-9a-f]{12})?$/;

function installPath(installId: InstallId): string {
  if (!INSTALL_ID.test(installId)) throw new Error('invalid installId');
  return `/api/installs/${installId}`;
}

function targetPath(targetId: TargetId): string {
  if (!TARGET_ID.test(targetId)) throw new Error('invalid targetId');
  return `/api/targets/${encodeURIComponent(targetId)}`;
}

// ---------------------------------------------------------------- one-time code exchange

/** The values the launcher put in `#code=...&target=...&tab=...`. */
export interface LaunchHash {
  code: string | null;
  target: string | null;
  tab: string | null;
}

export function parseLaunchHash(hash: string): LaunchHash {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!/(^|&)code=/.test(raw)) return {code: null, target: null, tab: null};
  const params = new URLSearchParams(raw);
  return {code: params.get('code'), target: params.get('target'), tab: params.get('tab')};
}

export type ExchangeOutcome = 'none' | 'exchanged' | 'rejected' | 'failed';

/**
 * Exchanges a `#code=` one-time code for dashboard access, then removes the
 * code from the address bar and history as soon as the server has answered
 * (success or rejection), so the code never lingers in history or bookmarks.
 * `routeHash` builds the app route kept in its place.
 */
export async function exchangeLaunchCode(routeHash: (launch: LaunchHash) => string): Promise<ExchangeOutcome> {
  const launch = parseLaunchHash(window.location.hash);
  if (launch.code === null) return 'none';
  const scrub = () => {
    const {pathname, search} = window.location;
    window.history.replaceState(null, '', `${pathname}${search}${routeHash(launch)}`);
  };
  let response: Response;
  try {
    response = await apiFetch('/api/auth/exchange', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: launch.code}),
    });
  } catch {
    // No answer: the code cannot be reused safely either, so drop it.
    scrub();
    return 'failed';
  }
  scrub();
  if (!response.ok) return 'rejected';
  try {
    const body = (await response.json()) as AuthExchangeResponse;
    if (body.ok !== true) return 'rejected';
    if (typeof body.upgradeProof !== 'string') return 'exchanged';
    const confirmation = await apiFetch('/api/auth/exchange', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({upgradeProof: body.upgradeProof}),
    });
    return confirmation.ok ? 'exchanged' : 'rejected';
  } catch {
    return 'rejected';
  }
}

// ---------------------------------------------------------------- endpoints

export function getSession(): Promise<SessionMeta> {
  return requestJson<SessionMeta>('/api/session');
}

export function getOverview(): Promise<OverviewResponse> {
  return requestJson<OverviewResponse>('/api/overview');
}

export function reconcileOverview(): Promise<OverviewResponse> {
  return postJson<OverviewResponse>('/api/overview/reconcile', {});
}

export function getWikiExtractorSettings(signal: AbortSignal): Promise<WikiExtractorSettings> {
  return requestJson('/api/wiki-extractor-settings', {signal});
}

export function getTeacherModelSettings(signal: AbortSignal): Promise<TeacherModelSettings> {
  return requestJson('/api/teacher-model-settings', {signal});
}

export function setTeacherModel(host: TeacherModelHost, model: string | null): Promise<{model: string | null}> {
  return postJson('/api/teacher-model-settings/model', {host, model});
}

export function setTeacherEffort(host: TeacherModelHost, effort: TeacherEffort):
  Promise<{host: TeacherModelHost; effort: TeacherEffort; options: string[]}> {
  return postJson('/api/teacher-model-settings/effort', {host, effort});
}

export function getSearchNeedSettings(signal: AbortSignal): Promise<SearchNeedSettings> {
  return requestJson('/api/search-need-settings', {signal});
}

export function setSearchNeedMode(mode: SearchNeedGlobalMode): Promise<SearchNeedSettings> {
  return postJson('/api/search-need-settings/mode', {mode});
}

export function setWikiExtractorCli(change: WikiExtractorCliSetting): Promise<WikiExtractorCliSetting> {
  return postJson('/api/wiki-extractor-settings/cli', change);
}

export function getWikiExtractorModels(cli: WikiExtractorCli, signal: AbortSignal): Promise<WikiExtractorModelCatalog> {
  return requestJson(`/api/wiki-extractor-settings/models?${new URLSearchParams({cli})}`, {signal});
}

export function setWikiExtractorModel(change: WikiExtractorModelSetting): Promise<WikiExtractorModelSetting> {
  return postJson('/api/wiki-extractor-settings/model', change);
}

export function setWikiExtractorEffort(change: WikiExtractorEffortSetting): Promise<WikiExtractorEffortSetting> {
  return postJson('/api/wiki-extractor-settings/effort', change);
}

export function getInstallErrors(installId: InstallId, opts: {details: boolean; hours?: number}): Promise<ErrorsResponse> {
  const query = new URLSearchParams({hours: String(opts.hours ?? 24), details: opts.details ? '1' : '0'});
  return requestJson<ErrorsResponse>(`${installPath(installId)}/errors?${query.toString()}`);
}

export function getRecallEditInput(installId: InstallId, request: string, signal: AbortSignal):
  Promise<RecallEditInput | null> {
  return requestJson(`${installPath(installId)}/recalls/edit?${new URLSearchParams({request})}`, {signal});
}

export function getInstallRecalls(query: {
  installId: InstallId;
  hours: number;
  outcome: RecallOutcome | null;
  host: HostName | null;
  target: TargetId | null;
}): Promise<RecallsResponse> {
  const params = new URLSearchParams({hours: String(query.hours)});
  if (query.outcome !== null) params.set('outcome', query.outcome);
  if (query.host !== null) params.set('host', query.host);
  if (query.target !== null) params.set('target', query.target);
  return requestJson<RecallsResponse>(`${installPath(query.installId)}/recalls?${params.toString()}`);
}

export function getWikiList(
  targetId: TargetId,
  query: {status?: WikiListFilter; q?: string; limit?: number},
): Promise<WikiListResponse> {
  const params = new URLSearchParams();
  if (query.status !== undefined) params.set('status', query.status);
  if (query.q !== undefined && query.q !== '') params.set('q', query.q);
  if (query.limit !== undefined) params.set('limit', String(query.limit));
  const qs = params.toString();
  return requestJson<WikiListResponse>(`${targetPath(targetId)}/wiki${qs === '' ? '' : `?${qs}`}`);
}

export function getWikiCard(targetId: TargetId, rel: string): Promise<WikiCardDetail> {
  const params = new URLSearchParams({rel});
  return requestJson<WikiCardDetail>(`${targetPath(targetId)}/wiki/card?${params.toString()}`);
}

export function getWikiSource(
  targetId: TargetId,
  rel: string,
  highlights: readonly {startLine: number; endLine: number}[],
): Promise<WikiSourceResponse> {
  const params = new URLSearchParams({rel});
  if (highlights.length > 0) {
    params.set('highlights', highlights.map(range => `${range.startLine}-${range.endLine}`).join(','));
  }
  return requestJson<WikiSourceResponse>(`${targetPath(targetId)}/wiki/source?${params.toString()}`);
}

export function runQueryPlayground(
  targetId: TargetId,
  body: {prompt: string; useSemantic: boolean; useSelector: boolean; searchNeed?: SearchNeedMode; timeoutMs?: number},
): Promise<DryRunRecallResponse> {
  return postJson<DryRunRecallResponse>(`${targetPath(targetId)}/query-playground`, body);
}

export function getRuntime(): Promise<RuntimeResponse> {
  return requestJson<RuntimeResponse>('/api/runtime');
}

export function getWakeResources(signal: AbortSignal): Promise<WakeResources> {
  return requestJson<WakeResources>('/api/runtime/resources', {signal});
}

/** Disk usage is computed separately from `/api/runtime` because walking the state tree can be slow. */
export function getRuntimeDisk(refresh = false): Promise<{disk: DiskUsageItem[]}> {
  return requestJson<{disk: DiskUsageItem[]}>(`/api/runtime/disk?refresh=${refresh ? '1' : '0'}`);
}

export function getInstallLearning(installId: InstallId): Promise<LearningResponse> {
  return requestJson<LearningResponse>(`${installPath(installId)}/learning`);
}

export function getSelectorModels(installId: InstallId, signal: AbortSignal): Promise<SelectorModels> {
  return requestJson<SelectorModels>(`${installPath(installId)}/learning/models`, {signal});
}

export function selectSelectorModel(installId: InstallId, modelId: string, revision: string): Promise<unknown> {
  return postJson<unknown>(`${installPath(installId)}/learning/models/select`, {modelId, revision, confirmed: true});
}

export async function putPreferences(changes: Partial<UiPreferences>): Promise<UiPreferences> {
  const response = await putJson<{preferences: UiPreferences}>('/api/preferences', changes);
  return response.preferences;
}

export function shutdownServer(): Promise<{stopping: boolean}> {
  return postJson<{stopping: boolean}>('/api/shutdown', {});
}

export function upgradeServer(payload: {tab?: TabId; targetId?: TargetId | null}): Promise<{upgrading: boolean; targetVersion: string}> {
  return postJson('/api/upgrade', payload);
}

export function getUiComments(status: 'open' | 'resolved' | 'all' = 'all'): Promise<UiCommentsResponse> {
  return requestJson<UiCommentsResponse>(`/api/comments?status=${encodeURIComponent(status)}`);
}

export function createUiComment(body: string, context: Partial<UiCommentContext>): Promise<{comment: UiComment}> {
  return postJson('/api/comments', {body, context});
}

export function updateUiComment(id: string, changes: {status?: UiCommentStatus; body?: string}): Promise<{comment: UiComment}> {
  return postJson('/api/comments/update', {id, ...changes});
}

export function deleteUiComment(id: string): Promise<{deleted: boolean; id: string}> {
  return postJson('/api/comments/delete', {id});
}

export function syncTarget(targetId: TargetId): Promise<SyncActionResponse> {
  return postJson<SyncActionResponse>(`${targetPath(targetId)}/actions/sync`, {});
}

export function getProjectSettings(targetId: TargetId): Promise<ProjectSettingsState> {
  return requestJson<ProjectSettingsState>(`${targetPath(targetId)}/actions/settings`);
}

export function previewProjectSettings(
  targetId: TargetId,
  proposed: {skipPaths?: string[]; diagnostics?: boolean | null},
): Promise<ProjectSettingsPreview> {
  return postJson<ProjectSettingsPreview>(`${targetPath(targetId)}/actions/settings/preview`, proposed);
}

export function applyProjectSettings(
  targetId: TargetId,
  previewSha256: string,
  proposed: {skipPaths?: string[]; diagnostics?: boolean | null},
): Promise<{status: string; previewSha256: string}> {
  return postJson(`${targetPath(targetId)}/actions/settings/apply`, {previewSha256, proposed});
}

export function previewWikiReverify(targetId: TargetId, rel: string): Promise<WikiCardActionPreview> {
  return postJson<WikiCardActionPreview>(`${targetPath(targetId)}/actions/wiki-reverify/preview`, {rel});
}

export function applyWikiReverify(
  targetId: TargetId,
  rel: string,
  previewSha256: string,
): Promise<WikiCardActionApplyResponse> {
  return postJson<WikiCardActionApplyResponse>(`${targetPath(targetId)}/actions/wiki-reverify/apply`, {rel, previewSha256});
}

export function previewWikiRecompile(targetId: TargetId, rel: string): Promise<WikiCardActionPreview> {
  return postJson<WikiCardActionPreview>(`${targetPath(targetId)}/actions/wiki-recompile/preview`, {rel});
}

export function applyWikiRecompile(
  targetId: TargetId,
  rel: string,
  previewSha256: string,
): Promise<WikiCardActionApplyResponse> {
  return postJson<WikiCardActionApplyResponse>(`${targetPath(targetId)}/actions/wiki-recompile/apply`, {rel, previewSha256});
}

export function previewWikiBulkReverify(targetId: TargetId): Promise<WikiBulkActionPreview> {
  return postJson<WikiBulkActionPreview>(`${targetPath(targetId)}/actions/wiki-reverify-bulk/preview`, {});
}

export function applyWikiBulkReverify(
  targetId: TargetId,
  previewSha256: string,
): Promise<WikiBulkActionApplyResponse> {
  return postJson<WikiBulkActionApplyResponse>(`${targetPath(targetId)}/actions/wiki-reverify-bulk/apply`, {previewSha256});
}

export function previewWikiBulkRecompile(targetId: TargetId): Promise<WikiBulkActionPreview> {
  return postJson<WikiBulkActionPreview>(`${targetPath(targetId)}/actions/wiki-recompile-bulk/preview`, {});
}

export function applyWikiBulkRecompile(
  targetId: TargetId,
  previewSha256: string,
): Promise<WikiBulkActionApplyResponse> {
  return postJson<WikiBulkActionApplyResponse>(`${targetPath(targetId)}/actions/wiki-recompile-bulk/apply`, {previewSha256});
}

export function previewRestoreTarget(targetId: TargetId): Promise<RestoreActionPreview> {
  return postJson<RestoreActionPreview>(`${targetPath(targetId)}/actions/restore/preview`, {});
}

export function applyRestoreTarget(targetId: TargetId, previewSha256: string): Promise<Record<string, unknown>> {
  return postJson(`${targetPath(targetId)}/actions/restore/apply`, {previewSha256});
}

export function previewCleanup(scope: CleanupScope): Promise<CleanupPreviewResponse> {
  return postJson<CleanupPreviewResponse>('/api/actions/cleanup/preview', {scope});
}

export function applyCleanup(scope: CleanupScope, previewSha256: string): Promise<CleanupApplyResponse> {
  return postJson<CleanupApplyResponse>('/api/actions/cleanup/apply', {scope, previewSha256});
}

export function previewWikiTrash(): Promise<WikiTrashPreview> {
  return postJson<WikiTrashPreview>('/api/actions/wiki-trash/preview', {});
}

export function refreshWikiTrashInventory(): Promise<{status: 'refreshing' | 'already_running'}> {
  return postJson('/api/actions/wiki-trash/refresh-inventory', {});
}

export function applyWikiTrash(previewSha256: string): Promise<WikiTrashApplyResponse> {
  return postJson<WikiTrashApplyResponse>('/api/actions/wiki-trash/apply', {previewSha256});
}

export function previewLearningTeacher(installId: InstallId, enabled: boolean): Promise<TeacherActionPreview> {
  return postJson<TeacherActionPreview>(`${installPath(installId)}/actions/learning/teacher/preview`, {enabled});
}

export function applyLearningTeacher(
  installId: InstallId,
  enabled: boolean,
  previewSha256: string,
): Promise<Record<string, unknown>> {
  return postJson(`${installPath(installId)}/actions/learning/teacher/apply`, {enabled, previewSha256});
}

export function previewLearningRollback(installId: InstallId): Promise<RollbackActionPreview> {
  return postJson<RollbackActionPreview>(`${installPath(installId)}/actions/learning/rollback/preview`, {});
}

export function applyLearningRollback(installId: InstallId, previewSha256: string): Promise<Record<string, unknown>> {
  return postJson(`${installPath(installId)}/actions/learning/rollback/apply`, {previewSha256});
}

export function previewOnboarding(projectPath: string): Promise<OnboardingPreviewResponse> {
  return postJson<OnboardingPreviewResponse>('/api/onboarding/preview', {projectPath});
}

export function applyOnboardingStep(payload: {
  step: 'prepare' | 'status' | 'finalize' | 'activate';
  projectPath: string;
  stateRoot: string;
  installId?: string;
  originSha256?: string;
  providerSha256?: string;
  previewSha256?: string;
}): Promise<OnboardingStepResult> {
  return postJson<OnboardingStepResult>('/api/onboarding/apply', payload);
}
