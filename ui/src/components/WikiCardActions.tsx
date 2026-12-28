// Wiki maintenance status and explicit recovery actions for individual cards.

import {useState} from 'preact/hooks';
import type {
  WikiCardActionApplyResponse,
  WikiCardActionPreview,
  WikiCardDetail,
  WikiCardStatus,
  WikiGeneratedSummary,
  WikiLedgerSummary,
  WikiVerifyOutcome,
} from '../api/types';
import {formatClock, formatCount, safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';
import {Badge, type Tone} from './Badge';

const DEFERRED_REASON_LABELS: Record<string, string> = {
  engines_cooling: 'CLI를 잠시 쉬게 하는 중',
  extractor_unavailable: '추출·검수 CLI를 잠시 쓸 수 없음',
  producing_engine_unavailable: '카드를 만든 CLI가 설치되지 않았거나 실행 파일을 찾을 수 없음',
  verify_timeout: '검수 응답 시간 초과',
  source_unreadable: '원문을 잠시 읽을 수 없음',
  source_unknown: '원문 상태를 잠시 확인할 수 없음',
  card_unreadable: '카드 파일을 잠시 읽을 수 없음',
  refresh_unresolved: '아직 처리하지 않은 원문 변경이 있음',
  publish_write_failed: '검수 결과를 일시적으로 게시하지 못함',
  publish_exchange_unsupported: '파일 시스템이 안전한 파일 교체를 지원하지 않음',
  provenance_intent_write_failed: '검수 출처를 일시적으로 기록하지 못함',
  source_policy_incompatible: '원문 경로 정책이 맞지 않음',
  resource_deferred: '시스템 자원 여유를 기다리는 중',
  source_folder_excluded: 'skipPaths 제외 경로',
  requeue_exhausted: '재시도 한도 초과(자동 중단)',
  legacy_history_unverified: '이전 버전 검수 이력을 확인할 수 없음',
  invalid_verdict: '검수 응답 형식 오류',
  invalid_extractor_json: '추출 응답 형식 오류',
  kept: '판정 기록 완료(보존)',
  discarded: '휴지통으로 이동(연속 부정 판정)',
  verified: '검수 통과',
  publish_held: '게시 보류(원문 변경)',
  source_changed_during_verify: '검수 중 원문 변경',
  stale_revision: '검수 중 원문 변경',
  review_unreturned_entry_unproved: '응답을 잃었는지 확인할 수 없음',
  review_transport_exhausted: 'CLI 호출이 거듭 실패함',
  review_no_unreturned_entry: '판정 없이 종료됨',
  review_evidence_missing: '검수 실행 기록이 없음',
  review_recovery_interrupted: '보정 검수가 중단됨',
};

// A review closed without an answer. No automatic review follows; a person can still request one.
const SETTLED_WITHOUT_ANSWER: ReadonlySet<string> = new Set([
  'review_unreturned_entry_unproved',
  'review_transport_exhausted',
  'review_no_unreturned_entry',
  'review_evidence_missing',
  'review_recovery_interrupted',
]);

function reasonLabel(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return DEFERRED_REASON_LABELS[reason] ?? reason;
}

function jobReasonLabel(state: string | null, reason: string | null | undefined): string | null {
  // An exhausted but still open job waits for a verifier CLI; it is not stopped.
  if (state === 'deferred' && reason === 'requeue_exhausted') return '검수 CLI 환경이 바뀌기를 기다리는 중';
  return reasonLabel(reason);
}

// ---------------------------------------------------------------- 1.x migration banner

export function WikiV1MigrationBanner(props: {ledger: WikiLedgerSummary}) {
  if (!props.ledger.v1PendingMigration) return null;
  return (
    <div class="wiki-status-banner" role="status" aria-label="1.x 검수 대기열 자동 이관 대기">
      <Badge tone="amber">
        1.x 검수 대기열 {formatCount(props.ledger.v1VerifyQueueCount)}건 자동 이관 대기
      </Badge>
      <span class="card-sub">
        다음 자동 동기화·컴파일 때 위키 작업 기록으로 옮깁니다. 대시보드를 닫아도 백그라운드에서 계속됩니다.
      </span>
    </div>
  );
}

// ---------------------------------------------------------------- verify badge

export interface VerifyFields {
  verdict: string | null;
  result: string | null;
  jobState: string | null;
  jobReason?: string | null;
}

interface BadgeInfo {
  tone: Tone;
  label: string;
  title: string;
}

function openJobBadge(jobState: string, jobReason: string | null | undefined): BadgeInfo {
  const why = jobReasonLabel(jobState, jobReason);
  if (jobState === 'claimed') {
    return {tone: 'muted', label: '검수 처리 중', title: '백그라운드 워커가 이 카드를 검수하고 있습니다.'};
  }
  if (jobState === 'deferred' || (jobState === 'queued' && why !== null)) {
    return {
      tone: 'amber',
      label: '검수 보류',
      title: `검수를 잠시 보류했습니다(${why ?? '재시도 대기'}). 원인이 풀리면 자동으로 다시 시작합니다.`,
    };
  }
  return {tone: 'muted', label: '검수 대기', title: '검수 대기열에서 차례를 기다리고 있습니다. 백그라운드에서 처리합니다.'};
}

function isHaltedVerify(fields: VerifyFields): boolean {
  return (
    (fields.jobState === 'dropped' && fields.jobReason === 'requeue_exhausted')
    || fields.result === 'requeue_exhausted'
    || fields.result === 'invalid_verdict'
    || fields.result === 'invalid_extractor_json'
    || SETTLED_WITHOUT_ANSWER.has(fields.result ?? '')
  );
}

function haltedReason(fields: VerifyFields): string | null {
  const settled = SETTLED_WITHOUT_ANSWER.has(fields.result ?? '');
  return reasonLabel(settled ? fields.result : fields.jobReason ?? fields.result);
}

const STATIC_TERMINAL_BADGES: Record<string, BadgeInfo> = {
  fail: {
    tone: 'red',
    label: '검수 실패',
    title: '마지막 검수에서 카드 내용이 원문과 맞지 않는다고 판정했습니다. 카드는 지우지 않으며 원문이 바뀌면 자동으로 다시 만듭니다.',
  },
  inconclusive: {
    tone: 'amber',
    label: '판정 유보',
    title: '마지막 검수에서 판정을 미뤘습니다. 카드는 그대로 두고, 원문이 바뀌면 자동으로 다시 만들어 검수합니다.',
  },
  pass: {
    tone: 'amber',
    label: '기록 불일치',
    title: '작업 기록에는 검수 통과로 남아 있지만 카드 파일의 상태는 generated입니다.',
  },
};

function terminalBadge(fields: VerifyFields): BadgeInfo | null {
  if (fields.result === 'publish_held') {
    return {
      tone: 'muted',
      label: '게시 보류',
      title: '검수는 통과했지만 검수하는 동안 원문이 바뀌어 게시를 보류했습니다. 오류가 아닙니다. 통과 판정은 저장해 두었으므로 원문이 돌아오면 추가 과금 없이 자동으로 게시합니다. 바뀐 원문은 새 버전으로 자동 갱신합니다.',
    };
  }
  if (fields.verdict !== null && fields.verdict in STATIC_TERMINAL_BADGES) {
    return STATIC_TERMINAL_BADGES[fields.verdict]!;
  }
  if (fields.result === 'verified') return STATIC_TERMINAL_BADGES.pass!;
  if (fields.result === 'legacy_history_unverified') {
    return {
      tone: 'muted',
      label: '이전 이력 미확인',
      title: '이전 버전의 기록이 만료되어 이 버전의 카드를 이미 검수했는지 확인할 수 없습니다. 중복 과금을 막기 위해 카드를 그대로 둡니다. 원문이 바뀌면 자동으로 다시 만들어 검수합니다.',
    };
  }
  if (isHaltedVerify(fields)) {
    const why = haltedReason(fields) ?? '중단';
    return {tone: 'muted', label: '검수 중단', title: `자동 검수가 중단되었습니다(${why}).`};
  }
  return null;
}

function badgeOf(fields: VerifyFields): BadgeInfo {
  if (fields.jobState === 'queued' || fields.jobState === 'claimed' || fields.jobState === 'deferred') {
    return openJobBadge(fields.jobState, fields.jobReason);
  }
  const done = terminalBadge(fields);
  if (done !== null) return done;
  return {
    tone: 'muted',
    label: '대기열 등록 전',
    title: '열린 검수 작업이 없고 아직 대기열에도 없습니다. 다음 자동 유지보수 때 검수할 조건이 되는지 확인합니다.',
  };
}

export function WikiVerifyBadge(props: {status: WikiCardStatus; fields: VerifyFields}) {
  if (props.status !== 'generated') return null;
  const info = badgeOf(props.fields);
  return <Badge tone={info.tone} title={info.title}>{info.label}</Badge>;
}

// ---------------------------------------------------------------- generated status bar

interface StatusChip {
  key: string;
  tone: Tone;
  label: string;
  count: number;
  title: string;
}

export function generatedChips(summary: WikiGeneratedSummary): StatusChip[] {
  const running = summary.runningJobs ?? 0;
  const queued = summary.queuedJobs ?? 0;
  const deferred = summary.deferredJobs ?? 0;
  const openFallback = running + queued + deferred === 0 ? summary.openJobs : 0;
  const rows: readonly [string, Tone, string, number | undefined, string][] = [
    ['running', 'muted', '검수 처리 중', running, '워커가 지금 검수하고 있는 generated 카드'],
    ['queued', 'muted', '검수 대기', queued + openFallback, '검수 대기열에 들어 있는 generated 카드'],
    ['deferred', 'amber', '검수 보류', deferred, 'CLI를 쉬게 하는 중이거나 일시 오류가 나는 등의 이유로 자동 재시도를 기다리는 카드'],
    ['publishHeld', 'muted', '게시 보류', summary.publishHeld, '검수는 통과했지만 검수하는 동안 원문이 바뀌어 게시를 보류한 카드. 오류가 아니며 원문이 돌아오면 추가 과금 없이 자동으로 게시합니다.'],
    ['awaiting', 'muted', '대기열 등록 전', summary.awaitingQueue, '열린 검수 작업이 없는 카드. 다음 자동 유지보수 때 검수할 조건이 되는지 확인합니다.'],
    ['failed', 'red', '검수 실패', summary.verdictFailed, '검수에서 원문과 맞지 않는다고 판정한 카드. 지우지 않으며 원문이 바뀌면 자동으로 다시 만듭니다.'],
    ['inconclusive', 'amber', '판정 유보', summary.verdictInconclusive, '검수에서 판정을 미룬 카드. 지우지 않으며 원문이 바뀌면 자동으로 다시 만들어 검수합니다.'],
    ['halted', 'muted', '검수 중단', summary.haltedJobs, '재시도 한도를 넘었거나, 응답 형식이 잘못되었거나, 판정 없이 끝나 자동 검수가 중단된 카드. 원문이 바뀌면 자동으로 다시 만듭니다.'],
    ['legacyUnverified', 'muted', '이전 이력 미확인', summary.legacyUnverified, '이전 검수 이력을 확인할 수 없는 카드. 카드 상세에서 한 장씩 다시 검수할 수 있습니다.'],
    ['staleChanged', 'amber', '원문 변경·재생성 대기', summary.staleSourceChanged, '원문이 바뀐 카드. 자동으로 다시 만든 뒤 새 버전을 검수합니다.'],
    ['sourceDeleted', 'red', '원문 삭제', summary.sourceDeleted, '인용한 원문이 사라진 카드. 자동으로 만든 카드이고 삭제 조건을 통과하면 보관본을 남기고 위키에서 자동으로 삭제합니다.'],
    ['mismatch', 'amber', '기록 불일치', summary.verdictPassedMismatch, '작업 기록에는 통과로 남아 있지만 카드 파일은 generated인 항목'],
    ['skipped', 'muted', 'skipPaths 제외', summary.skippedHidden, 'skipPaths 설정에 따라 자동 검수와 추천에서 제외된 카드'],
  ];
  return rows
    .filter((entry): entry is [string, Tone, string, number, string] => (entry[3] ?? 0) > 0)
    .map(([key, tone, label, count, title]) => ({key, tone, label, count, title}));
}

// ---------------------------------------------------------------- detail status panel

function missingOutcomeGuidance(staleReason: WikiCardDetail['staleReason']): string {
  if (staleReason === 'source_changed') {
    return '원문이 바뀌었습니다. 다음 자동 유지보수 때 바뀐 원문으로 카드를 다시 만들고 새 버전을 검수합니다.';
  }
  if (staleReason === 'source_deleted') {
    return '인용한 원문 파일이 삭제되었습니다. 자동으로 만든 카드이고 삭제 조건을 통과하면 보관본을 남기고 위키에서 자동으로 삭제합니다.';
  }
  return '열린 검수 작업이 없고 아직 대기열에도 없습니다. 다음 자동 유지보수 때 MemVane이 만든 카드인지와 설정을 확인해 처리합니다.';
}

function openOutcomeGuidance(outcome: WikiVerifyOutcome): string | null {
  if (outcome.jobState === 'claimed') {
    return '백그라운드 워커가 이 카드를 검수하고 있습니다. 대시보드를 닫아도 끝까지 진행합니다.';
  }
  if (outcome.jobState === 'deferred' || (outcome.jobState === 'queued' && outcome.jobReason !== null)) {
    const why = jobReasonLabel(outcome.jobState, outcome.jobReason);
    return `검수를 잠시 보류했습니다${why ? ` (${why})` : ''}. 원인이 풀리면 백그라운드에서 자동으로 다시 시작합니다.`;
  }
  if (outcome.jobState === 'queued') {
    return '검수 대기열에 들어 있습니다. 대시보드를 닫아도 백그라운드에서 처리합니다.';
  }
  return null;
}

const autoReverifyGuidance: Record<string, string> = {
  model_identity_unavailable: '검수에 쓴 모델 ID를 확인할 수 없어 첫 판정까지만 하고 자동 재검수를 종료했습니다.',
  auto_environment_wait: '검수 CLI가 실행되지 않았습니다. 실행할 수 있는 환경이 확인되면 같은 검수를 이어서 합니다.',
  publish_held: '통과 판정을 저장했습니다. 검수했던 원문이 돌아오면 추가 검수 없이 게시합니다.',
  regeneration_no_card: '인용 검사를 통과하지 못해 카드를 다시 만들려고 했지만 새 카드가 나오지 않았습니다.',
  regeneration_input_changed: '계획을 세운 뒤 카드나 원문이 바뀌어 카드를 다시 만드는 작업을 종료했습니다.',
  regeneration_candidate_rejected: '다시 만든 결과에서 기존 카드에 해당하는 후보를 하나로 정하지 못해 종료했습니다.',
  regeneration_source_exhausted: '카드를 다시 만드는 작업이 거듭 중단되어 종료했습니다.',
  regenerated_pending_review: '같은 원문을 재컴파일해 새 내용을 준비했습니다. 교체 검수가 끝나면 게시합니다.',
  plan_input_unavailable: '계획에 있던 카드나 인용 원문을 다시 읽지 못해 이번 기존 카드 검수를 종료했습니다.',
  regeneration_extraction_exhausted: '인용 검사에 실패한 카드를 다시 만들 때 쓰는 추출 1회를 이미 다 썼습니다.',
  regeneration_first_review_exhausted: '다시 만든 카드의 첫 검수 1회를 이미 다 썼습니다.',
  verify_disabled: '검수 설정이 꺼져 있어, 대기 중이던 자동 재검수를 종료했습니다.',
  card_ownership_changed: '검수한 파일이 처음 게시한 카드 파일과 달라 자동 재검수를 종료했습니다. 원문과 재컴파일 가능 여부를 확인하세요.',
  verify_input_changed: '검수에 넣는 내용이나 모델 설정이 첫 검수 때와 달라져 자동 재검수를 종료했습니다.',
  permanent_provider_gate: '공급자 계정 문제나 사용 한도 때문에 자동 재검수를 종료했습니다.',
  verify_settlement_exhausted: '저장된 판정을 카드에 반영하는 작업이 거듭 중단되어 자동 재검수를 종료했습니다.',
  requeue_exhausted: '검수를 실행하거나 판정을 저장하는 재시도 횟수를 다 써서 자동 재검수를 종료했습니다.',
};

function outcomeGuidance(outcome: WikiVerifyOutcome): string | null {
  const reason = outcome.autoReverifyReason;
  return (reason ? autoReverifyGuidance[reason] : null) ?? openOutcomeGuidance(outcome);
}

function statusGuidance(detail: WikiCardDetail): string {
  const outcome = detail.verifyOutcome;
  if (outcome === null) return missingOutcomeGuidance(detail.staleReason);
  const openMsg = outcomeGuidance(outcome);
  if (openMsg !== null) return openMsg;
  if (outcome.result === 'publish_held') {
    return '검수는 통과했지만 검수하는 동안 원문이 바뀌어 게시를 보류했습니다. 오류가 아니며 통과 판정은 저장되어 있습니다. 원문이 검수했던 내용으로 돌아오면 추가 유료 검수 없이 자동으로 게시합니다. 바뀐 원문이 그대로면 카드를 자동으로 다시 만들어 검수합니다.';
  }
  if (outcome.result === 'legacy_history_unverified') {
    return '이전 버전에서 이 버전의 카드를 검수했는지 확인할 수 없습니다. 원문이 그대로라면 카드 상세에서 다시 검수를 요청할 수 있습니다. 원문이 바뀌면 카드를 자동으로 다시 만들어 검수합니다.';
  }
  if (SETTLED_WITHOUT_ANSWER.has(outcome.result ?? '')) {
    return `자동 검수가 중단되었습니다(${reasonLabel(outcome.result)}). 원문이 바뀌면 카드를 자동으로 다시 만들어 검수합니다.`;
  }
  if (isHaltedVerify(outcome)) {
    return '재시도 한도를 넘었거나 응답 형식이 잘못되어 자동 검수가 중단되었습니다. 원문이 바뀌면 카드를 자동으로 다시 만들어 검수합니다.';
  }
  if (outcome.verdict === 'fail' || outcome.verdict === 'inconclusive') {
    return '이 버전은 이미 최종 검수 판정을 받아 유료 검수를 다시 하지 않습니다. 카드는 지우지 않습니다. 원문이 바뀌면 카드를 자동으로 다시 만들어 검수합니다.';
  }
  return '위키 카드의 생성, 검수, 중복 정리, 보관은 모두 백그라운드에서 자동으로 처리합니다.';
}

function formatOutcomeResult(result: string | null): string {
  if (result !== null && SETTLED_WITHOUT_ANSWER.has(result)) return reasonLabel(result) ?? result;
  if (result === 'publish_held' || result === 'requeue_exhausted' || result === 'legacy_history_unverified') {
    return reasonLabel(result) ?? result;
  }
  return result ?? '—';
}

function formatOutcomeJobState(state: string | null, reason: string | null): string {
  const why = jobReasonLabel(state, reason);
  if (state === null) return why ?? '—';
  return why === null ? state : `${state} · ${why}`;
}

export function OutcomeRows({outcome}: {outcome: WikiVerifyOutcome | null}) {
  if (outcome === null) return null;
  const rows: readonly [string, string][] = [
    ['verdict', outcome.verdict ?? '—'],
    ['result', formatOutcomeResult(outcome.result)],
    ['jobState', formatOutcomeJobState(outcome.jobState, outcome.jobReason)],
    ['engine', outcome.engine ?? '—'],
    ['ts', outcome.ts === null ? '—' : formatClock(outcome.ts)],
  ];
  return (
    <div class="table-wrap wiki-frontmatter">
      <table aria-label="검수 기록">
        <tbody>
          {rows.map(([label, value]) => <tr key={label}><th>{label}</th><td class="mono">{safeText(value)}</td></tr>)}
          {outcome.inconclusiveReasonClass ? <tr><th>판정 사유 분류</th><td>{safeText(outcome.inconclusiveReasonClass)}</td></tr> : null}
          {outcome.autoReverifyReason ? <tr><th>자동 재검수</th><td>{safeText(reasonLabel(outcome.autoReverifyReason) ?? outcome.autoReverifyReason)}</td></tr> : null}
        </tbody>
      </table>
    </div>
  );
}

export function outcomeFields(outcome: WikiVerifyOutcome | null): VerifyFields {
  return {
    verdict: outcome?.verdict ?? null,
    result: outcome?.result ?? null,
    jobState: outcome?.jobState ?? null,
    jobReason: outcome?.jobReason ?? null,
  };
}

function OutcomeReasons({outcome}: {outcome: WikiVerifyOutcome | null}) {
  if (outcome === null || outcome.reasons.length === 0) return null;
  return (
    <div>
      판정 사유
      <ul class="md-list">
        {outcome.reasons.map((reason, index) => <li key={index}>{safeText(reasonLabel(reason) ?? reason)}</li>)}
      </ul>
    </div>
  );
}

export interface DiscardedRecompileHandlers {
  canRecompile: boolean;
  previewRecompile: () => Promise<WikiCardActionPreview>;
  applyRecompile: (previewSha256: string) => Promise<WikiCardActionApplyResponse>;
  onQueued?: (() => void) | undefined;
}

type RecompileState =
  | {kind: 'idle'}
  | {kind: 'running'}
  | {kind: 'queued'}
  | {kind: 'error'; message: string};

function recompileErrorMessage(error: unknown): string {
  if (error instanceof Error) {
    const code = (error as Error & {code?: unknown}).code;
    return typeof code === 'string' && code !== '' ? `${code}: ${error.message}` : error.message;
  }
  return '재컴파일 요청에 실패했습니다.';
}

function DiscardedRecompileBar(props: {
  state: RecompileState;
  onRun: () => void;
}) {
  const {state, onRun} = props;
  const busy = state.kind === 'running';
  return (
    <div class="card-actions">
      <button
        type="button"
        class="btn btn-sm"
        disabled={busy || state.kind === 'queued'}
        onClick={onRun}
      >
        {busy ? '재컴파일 요청 중…' : '재컴파일'}
      </button>
      {state.kind === 'queued' ? <span class="card-sub">재컴파일이 대기열에 등록되었습니다.</span> : null}
      {state.kind === 'error' ? <span class="inline-error text-red">{safeText(state.message)}</span> : null}
    </div>
  );
}

function DiscardedStatusPanel(props: {
  detail: WikiCardDetail;
  recompile?: DiscardedRecompileHandlers | undefined;
  lockReason: string | null;
}) {
  const {detail, recompile} = props;
  const [state, setState] = useState<RecompileState>({kind: 'idle'});

  const runRecompile = async () => {
    if (!recompile || state.kind === 'running') return;
    setState({kind: 'running'});
    try {
      const preview = await recompile.previewRecompile();
      await recompile.applyRecompile(preview.previewSha256);
      setState({kind: 'queued'});
      recompile.onQueued?.();
    } catch (error) {
      setState({kind: 'error', message: recompileErrorMessage(error)});
    }
  };

  return (
    <section class="wiki-block" aria-label="휴지통 카드 상태">
      <div class="wiki-block-label">
        <Badge tone="red" title="검수에서 연속으로 부정 판정을 받아 휴지통으로 옮긴 카드입니다.">휴지통</Badge>
      </div>
      <div class="muted">
        검수에서 연속으로 부정 판정을 받아 휴지통으로 옮겼습니다. 원문을 편집하거나 아래 재컴파일 버튼을 누르면 되살릴 수 있습니다.
      </div>
      {recompile?.canRecompile
        ? <DiscardedRecompileBar state={state} onRun={() => void runRecompile()} />
        : <p class="card-sub">{props.lockReason}</p>}
      <OutcomeReasons outcome={detail.verifyOutcome} />
    </section>
  );
}

export interface LegacyReverifyHandlers {
  preview: () => Promise<WikiCardActionPreview>;
  apply: (previewSha256: string) => Promise<WikiCardActionApplyResponse>;
  onQueued: () => void;
}

function LegacyReverifyButton({review}: {review: LegacyReverifyHandlers}) {
  const [preview, setPreview] = useState<WikiCardActionPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [queued, setQueued] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    setBusy(true);
    setError(null);
    try {
      const value = await review.preview();
      if (!value.warning) {
        throw new Error('카드의 검수 상태가 바뀌었습니다. 카드 상세를 새로고침하세요.');
      }
      setPreview(value);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '다시 검수 미리보기를 불러오지 못했습니다.');
    } finally {
      setBusy(false);
    }
  };

  const confirm = async () => {
    if (preview === null || busy) return;
    setBusy(true);
    setError(null);
    try {
      await review.apply(preview.previewSha256);
      setQueued(true);
      setPreview(null);
      review.onQueued();
    } catch (reason) {
      const code = reason instanceof Error ? (reason as Error & {code?: unknown}).code : null;
      setError(code === 'engine_unknown'
        ? '카드를 생성한 CLI를 확인할 수 없습니다. 설정에서 위키 검수 CLI를 지정하세요.'
        : reason instanceof Error ? reason.message : '다시 검수 요청에 실패했습니다.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div class="card-actions">
      <button type="button" class="btn btn-sm" disabled={busy || queued} onClick={() => void load()}>
        {busy && preview === null ? '미리보기 중…' : '다시 검수'}
      </button>
      {queued ? <span class="card-sub" role="status">검수가 대기열에 등록되었습니다.</span> : null}
      {error && preview === null ? <span class="inline-error text-red">{safeText(error)}</span> : null}
      {preview === null ? null : (
        <ActionConfirmModal
          title="카드 다시 검수"
          description="선택한 카드 한 장을 다시 검수합니다."
          warning={preview.warning ?? null}
          previewSha256={preview.previewSha256}
          confirmLabel="다시 검수"
          busy={busy}
          error={error}
          onConfirm={() => void confirm()}
          onCancel={() => { setPreview(null); setError(null); }}
        />
      )}
    </div>
  );
}

export function WikiVerifyStatusPanel(props: {
  detail: WikiCardDetail;
  discardedRecompile?: DiscardedRecompileHandlers | undefined;
  legacyReverify?: LegacyReverifyHandlers | undefined;
  /** Why this checkout offers no recompile or re-verify; null when it does. */
  lockReason: string | null;
}) {
  const {detail} = props;
  if (detail.frontmatter.status === 'discarded') {
    return <DiscardedStatusPanel detail={detail} recompile={props.discardedRecompile} lockReason={props.lockReason} />;
  }
  if (detail.frontmatter.status !== 'generated') return null;
  return (
    <section class="wiki-block" aria-label="자동 검수 상태">
      <div class="muted">{statusGuidance(detail)}</div>
      {props.legacyReverify ? <LegacyReverifyButton review={props.legacyReverify} /> : null}
      {detail.legacyReverifyEligible && props.lockReason !== null ? <p class="card-sub">{props.lockReason}</p> : null}
      <OutcomeReasons outcome={detail.verifyOutcome} />
    </section>
  );
}
