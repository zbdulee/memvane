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
  engines_cooling: '생산 엔진 식힘 대기',
  extractor_unavailable: '추출·검수 CLI 일시 불가',
  producing_engine_unavailable: '생성 CLI 미설치·해석 불가',
  verify_timeout: '검수 응답 시간 초과',
  source_unreadable: '원문 일시 읽기 불가',
  source_unknown: '원문 상태 일시 확인 불가',
  card_unreadable: '카드 파일 일시 읽기 불가',
  refresh_unresolved: '미처리 원문 변경 확인 대기',
  publish_write_failed: '검수 결과 게시 일시 실패',
  publish_exchange_unsupported: '파일 시스템 원자 교체 미지원',
  provenance_intent_write_failed: '검수 출처 기록 일시 실패',
  source_policy_incompatible: '원문 경로 정책 미호환',
  resource_deferred: '시스템 자원 여유 대기',
  source_folder_excluded: 'skipPaths 제외 경로',
  requeue_exhausted: '재시도 한도 초과(자동 중단)',
  legacy_history_unverified: '이전 버전 검수 이력 미확인',
  invalid_verdict: '검수 응답 형식 오류',
  invalid_extractor_json: '추출 응답 형식 오류',
  kept: '판정 기록 완료(보존)',
  discarded: '휴지통 이동(연속 부정)',
  verified: '검수 통과',
  publish_held: '게시 보류(원문 변경)',
  source_changed_during_verify: '검수 중 원문 변경',
  stale_revision: '검수 중 원문 변경',
  review_unreturned_entry_unproved: '응답 유실 여부 확인 불가',
  review_transport_exhausted: 'CLI 호출 실패 반복',
  review_no_unreturned_entry: '판정 없이 종료',
  review_evidence_missing: '검수 실행 기록 없음',
  review_recovery_interrupted: '보정 검수 중단',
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
  if (state === 'deferred' && reason === 'requeue_exhausted') return '검수 CLI 환경 변경 대기';
  return reasonLabel(reason);
}

// ---------------------------------------------------------------- 1.x migration banner

export function WikiV1MigrationBanner(props: {ledger: WikiLedgerSummary}) {
  if (!props.ledger.v1PendingMigration) return null;
  return (
    <div class="wiki-status-banner" role="status" aria-label="1.x 검수 큐 자동 이관 대기">
      <Badge tone="amber">
        1.x 검수 큐 {formatCount(props.ledger.v1VerifyQueueCount)}건 자동 이관 대기
      </Badge>
      <span class="card-sub">
        다음 자동 동기화·컴파일 주기에서 위키 원장으로 이관되며 대시보드를 닫아도 백그라운드에서 이어집니다.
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
    return {tone: 'blue', label: '검수 처리 중', title: '백그라운드 worker가 이 카드를 검수하고 있습니다.'};
  }
  if (jobState === 'deferred' || (jobState === 'queued' && why !== null)) {
    const suffix = why === null ? '' : ` · ${why}`;
    return {
      tone: 'amber',
      label: '검수 보류',
      title: `일시 보류 상태(${why ?? '재시도 대기'})이며 조건이 회복되면 자동으로 재개됩니다.${suffix}`,
    };
  }
  return {tone: 'blue', label: '검수 대기', title: '위키 원장 검수 대기열에 등록되어 백그라운드 처리를 기다리고 있습니다.'};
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
    title: '마지막 검수에서 원문 불일치로 판정되었습니다. 카드는 삭제되지 않고 원문 변경 시 자동 재생성됩니다.',
  },
  inconclusive: {
    tone: 'amber',
    label: '판정 유보',
    title: '마지막 검수가 판정을 유보했습니다. 카드는 보존되며 원문 변경 시 자동 재검토됩니다.',
  },
  pass: {
    tone: 'purple',
    label: '원장 불일치',
    title: '원장에는 검수 통과로 기록됐지만 카드 파일 상태는 generated입니다.',
  },
};

function terminalBadge(fields: VerifyFields): BadgeInfo | null {
  if (fields.result === 'publish_held') {
    return {
      tone: 'amber',
      label: '게시 보류',
      title: '검수 통과 판정은 보존되었으나 검수 중 원문이 변경되어 게시가 보류된 정상 상태입니다. 원문이 돌아오면 추가 과금 없이 자동 게시되고, 변경된 원문은 새 revision으로 자동 갱신됩니다.',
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
      title: '이전 버전 기록 만료로 이 revision의 검수 이력을 확인할 수 없어 중복 과금 방지를 위해 보존 중입니다. 원문 변경 시 자동 재생성·검수됩니다.',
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
    label: '큐 등록 전',
    title: '열린 검수 작업이 없으며 아직 대기열에 등록되지 않았습니다. 다음 자동 유지보수 주기에서 조건을 확인합니다.',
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

function generatedChips(summary: WikiGeneratedSummary): StatusChip[] {
  const running = summary.runningJobs ?? 0;
  const queued = summary.queuedJobs ?? 0;
  const deferred = summary.deferredJobs ?? 0;
  const openFallback = running + queued + deferred === 0 ? summary.openJobs : 0;
  const rows: readonly [string, Tone, string, number | undefined, string][] = [
    ['running', 'blue', '검수 처리 중', running, 'worker가 현재 검수 중인 generated 카드'],
    ['queued', 'blue', '검수 대기', queued + openFallback, '원장 검수 대기열에 등록된 generated 카드'],
    ['deferred', 'amber', '검수 보류', deferred, '엔진 식힘·일시 오류 등으로 자동 재시도 대기 중인 카드'],
    ['publishHeld', 'amber', '게시 보류', summary.publishHeld, '검수는 통과했으나 검수 중 원문 변경으로 게시가 보류된 정상 상태(원문 복귀 시 무과금 자동 게시)'],
    ['awaiting', 'muted', '큐 등록 전', summary.awaitingQueue, '열린 작업이 없으며 다음 자동 유지보수 주기에서 검수 적격 여부를 확인하는 카드'],
    ['failed', 'red', '검수 실패', summary.verdictFailed, '검수 실패 판정으로 보존된 카드(원문 변경 시 자동 재생성)'],
    ['inconclusive', 'amber', '판정 유보', summary.verdictInconclusive, '판정 유보로 보존된 카드(원문 변경 시 자동 재검토)'],
    ['halted', 'muted', '검수 중단', summary.haltedJobs, '재시도 한도 초과, 응답 형식 오류 또는 판정 없는 종료로 자동 검수가 중단된 카드(원문 변경 시 자동 재생성)'],
    ['legacyUnverified', 'muted', '이전 이력 미확인', summary.legacyUnverified, '이전 검수 이력을 확인할 수 없는 카드입니다. 카드 상세에서 건별로 다시 검수할 수 있습니다.'],
    ['staleChanged', 'amber', '원문 변경·재생성 대기', summary.staleSourceChanged, '원문 내용이 바뀌어 자동 재생성 후 새 revision 검수를 기다리는 카드'],
    ['sourceDeleted', 'red', '원문 삭제', summary.sourceDeleted, '인용 원문이 사라진 카드(소유권·가드 충족 시 복구본 보관 후 자동 정리)'],
    ['mismatch', 'purple', '원장 불일치', summary.verdictPassedMismatch, '원장에는 통과로 기록됐으나 카드 파일이 generated인 항목'],
    ['skipped', 'muted', 'skipPaths 제외', summary.skippedHidden, 'skipPaths 설정으로 자동 검수·추천에서 제외된 카드'],
  ];
  return rows
    .filter((entry): entry is [string, Tone, string, number, string] => (entry[3] ?? 0) > 0)
    .map(([key, tone, label, count, title]) => ({key, tone, label, count, title}));
}

export function WikiGeneratedStatusBar(props: {summary: WikiGeneratedSummary | undefined}) {
  const {summary} = props;
  if (!summary || summary.total === 0) return null;
  const chips = generatedChips(summary);
  return (
    <div class="wiki-status-bar" role="region" aria-label="generated 카드 자동 처리 상태">
      <div class="cell-badges">
        <Badge tone="amber" title="현재 체크아웃에 있는 generated 상태 카드 총수">
          generated {formatCount(summary.total)}건
        </Badge>
        {chips.map(item => (
          <Badge key={item.key} tone={item.tone} title={item.title}>
            {item.label} {formatCount(item.count)}
          </Badge>
        ))}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- detail status panel

function missingOutcomeGuidance(staleReason: WikiCardDetail['staleReason']): string {
  if (staleReason === 'source_changed') {
    return '원문이 변경되었습니다. 다음 자동 유지보수 주기에서 원문 기준 재생성 후 새 revision으로 검수됩니다.';
  }
  if (staleReason === 'source_deleted') {
    return '인용한 원문 파일이 삭제되었습니다. 자동 생성 전용 카드이고 삭제 가드를 통과하면 복구본을 남기고 자동 보관됩니다.';
  }
  return '현재 열린 검수 작업이 없고 아직 대기열에 등록되지 않았습니다. 다음 자동 유지보수 주기에서 소유권·설정을 확인해 자동으로 처리합니다.';
}

function openOutcomeGuidance(outcome: WikiVerifyOutcome): string | null {
  if (outcome.jobState === 'claimed') {
    return '백그라운드 worker가 이 카드를 검수하고 있습니다. 대시보드를 닫아도 완료됩니다.';
  }
  if (outcome.jobState === 'deferred' || (outcome.jobState === 'queued' && outcome.jobReason !== null)) {
    const why = jobReasonLabel(outcome.jobState, outcome.jobReason);
    return `검수가 일시 보류되었습니다${why ? ` (${why})` : ''}. 원인이 해소되면 백그라운드에서 자동으로 재개됩니다.`;
  }
  if (outcome.jobState === 'queued') {
    return '위키 원장 검수 대기열에 등록되어 있습니다. 대시보드를 닫아도 백그라운드에서 처리됩니다.';
  }
  return null;
}

const autoReverifyGuidance: Record<string, string> = {
  model_identity_unavailable: '검수에 사용한 모델 ID를 확인할 수 없어 첫 판정에서 자동 재검수를 종료했습니다.',
  auto_environment_wait: '검수기가 실행되지 않았습니다. 실행 가능한 환경이 확인되면 같은 검수를 재개합니다.',
  publish_held: '통과 판정을 저장했습니다. 검수했던 원문이 돌아오면 추가 검수 없이 게시합니다.',
  regeneration_no_card: '인용 검사를 통과하지 못해 재생성을 시도했습니다. 새 카드가 생성되지 않았습니다.',
  regeneration_input_changed: '카드나 원문이 계획을 만들 때와 달라 재생성을 종료했습니다.',
  regeneration_candidate_rejected: '재생성 답에서 기존 카드와 일치하는 후보 하나를 확정하지 못해 종료했습니다.',
  regeneration_source_exhausted: '재생성 작업이 반복해서 중단되어 종료했습니다.',
  regenerated_pending_review: '같은 원문의 재컴파일이 새 내용을 준비했습니다. 교체 검수가 끝나면 게시합니다.',
  plan_input_unavailable: '계획에 있던 카드나 인용 원문을 다시 읽지 못해 이번 소급 작업을 종료했습니다.',
  regeneration_extraction_exhausted: '인용 검사 실패 뒤 재생성 추출 1회를 소진했습니다.',
  regeneration_first_review_exhausted: '재생성 세대의 첫 검수 1회를 소진했습니다.',
  verify_disabled: '검수 설정이 꺼져 대기 중이던 자동 재검수를 종료했습니다.',
  card_ownership_changed: '검수한 파일이 최초 게시한 카드와 달라 자동 재검수를 종료했습니다. 원문이나 재컴파일 가능 여부를 확인하세요.',
  verify_input_changed: '첫 검수 때와 검수 입력이나 모델 설정이 달라 자동 재검수를 종료했습니다.',
  permanent_provider_gate: '공급자 계정이나 사용 한도 때문에 자동 재검수를 종료했습니다.',
  verify_settlement_exhausted: '저장된 판정을 정산하는 작업이 반복해서 중단되어 자동 재검수를 종료했습니다.',
  requeue_exhausted: '검수 실행 또는 판정 저장 재시도가 소진되어 자동 재검수를 종료했습니다.',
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
    return '검수 통과 판정은 원장에 보존되었으나 검수 중 원문이 변경되어 게시가 보류된 정상 상태입니다. 원문이 이전 revision으로 돌아오면 추가 유료 검수 없이 자동 게시되며, 변경된 원문이 유지되면 새 revision으로 자동 재생성·검수됩니다.';
  }
  if (outcome.result === 'legacy_history_unverified') {
    return '이전 버전에서 이 카드 버전을 검수했는지 확인할 수 없습니다. 원문이 그대로라면 카드 상세에서 다시 검수를 요청할 수 있습니다. 원문이 바뀌면 새 버전으로 자동 재생성·검수됩니다.';
  }
  if (SETTLED_WITHOUT_ANSWER.has(outcome.result ?? '')) {
    return `자동 검수가 중단되었습니다(${reasonLabel(outcome.result)}). 원문 내용이 바뀌면 새 revision으로 자동 재생성·검수됩니다.`;
  }
  if (isHaltedVerify(outcome)) {
    return '워커 중단으로 재시도 한도를 초과해 자동 검수가 중단되었습니다. 원문 내용이 바뀌면 새 revision으로 자동 재생성·검수됩니다.';
  }
  if (outcome.verdict === 'fail' || outcome.verdict === 'inconclusive') {
    return '이 revision의 최종 검수 판정이 기록되어 중복 유료 검수를 생략하며 카드를 삭제하지 않습니다. 원문 내용이 바뀌면 자동으로 재생성·재검수됩니다.';
  }
  return '위키 생성·검수·중복 정리·보관은 모두 백그라운드에서 자동으로 처리됩니다.';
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

function OutcomeRows({outcome}: {outcome: WikiVerifyOutcome | null}) {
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
      <table>
        <tbody>
          {rows.map(([label, value]) => <tr key={label}><th>{label}</th><td class="mono">{safeText(value)}</td></tr>)}
          {outcome.inconclusiveReasonClass ? <tr><th>판정 사유 분류</th><td>{safeText(outcome.inconclusiveReasonClass)}</td></tr> : null}
          {outcome.autoReverifyReason ? <tr><th>자동 재검수</th><td>{safeText(reasonLabel(outcome.autoReverifyReason) ?? outcome.autoReverifyReason)}</td></tr> : null}
          <tr>
            <th>reasons</th>
            <td>{outcome.reasons.length === 0 ? '—' : outcome.reasons.map((reason, index) => <div key={index}>{safeText(reasonLabel(reason) ?? reason)}</div>)}</td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}

function outcomeFields(outcome: WikiVerifyOutcome | null): VerifyFields {
  return {
    verdict: outcome?.verdict ?? null,
    result: outcome?.result ?? null,
    jobState: outcome?.jobState ?? null,
    jobReason: outcome?.jobReason ?? null,
  };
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
        <Badge tone="red" title="연속 검수 부정으로 휴지통으로 이동된 카드입니다.">휴지통</Badge>
      </div>
      <div class="muted">
        연속 검수 부정으로 휴지통으로 이동되었습니다. 원문을 편집하거나 아래 재컴파일 버튼으로 회복할 수 있습니다.
      </div>
      {recompile?.canRecompile
        ? <DiscardedRecompileBar state={state} onRun={() => void runRecompile()} />
        : null}
      <OutcomeRows outcome={detail.verifyOutcome} />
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
}) {
  const {detail} = props;
  if (detail.frontmatter.status === 'discarded') {
    return <DiscardedStatusPanel detail={detail} recompile={props.discardedRecompile} />;
  }
  if (detail.frontmatter.status !== 'generated') return null;
  return (
    <section class="wiki-block" aria-label="자동 검수 상태">
      <div class="wiki-block-label">
        <WikiVerifyBadge status={detail.frontmatter.status} fields={outcomeFields(detail.verifyOutcome)} />
      </div>
      <div class="muted">{statusGuidance(detail)}</div>
      {props.legacyReverify ? <LegacyReverifyButton review={props.legacyReverify} /> : null}
      <OutcomeRows outcome={detail.verifyOutcome} />
    </section>
  );
}
