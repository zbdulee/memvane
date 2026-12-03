// Wiki verify visibility and manual recovery: the 1.x migration banner, the verify badge and the
// re-verify / re-compile panel of a generated card. Every action is preview -> confirm -> apply.

import {useEffect, useLayoutEffect, useRef, useState} from 'preact/hooks';
import {
  applyWikiBulkRecompile,
  applyWikiBulkReverify,
  applyWikiRecompile,
  applyWikiReverify,
  previewWikiBulkRecompile,
  previewWikiBulkReverify,
  previewWikiRecompile,
  previewWikiReverify,
  syncTarget,
} from '../api/client';
import type {
  ReadOnlyReason,
  WikiBulkActionPreview,
  WikiCardActionKind,
  WikiCardActionPreview,
  WikiCardDetail,
  WikiCardStatus,
  WikiGeneratedSummary,
  WikiLedgerSummary,
  WikiVerifyOutcome,
  WorktreeNode,
} from '../api/types';
import {formatClock, formatCount, safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';
import {Badge, type Tone} from './Badge';
import {readOnlyHint} from './ProjectActionsBar';

export interface WikiActionGate {
  selected: WorktreeNode;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null | undefined;
}

const OPEN_JOB_STATES: readonly string[] = ['queued', 'claimed', 'deferred'];

const ACTION_COPY: Record<WikiCardActionKind, {title: string; confirm: string; description: string}> = {
  reverify: {
    title: '카드 다시 검수',
    confirm: '다시 검수 요청',
    description: '검수 모델(LLM)을 호출해 이 카드를 원문과 다시 대조합니다. 호출은 백그라운드 worker가 실행하며 모델 사용량이 발생할 수 있습니다.',
  },
  recompile: {
    title: '원문 재추출',
    confirm: '원문 재추출 요청',
    description: '인용한 원문을 다시 읽고 추출 모델(LLM)을 호출해 카드를 새로 만듭니다. 호출은 백그라운드 worker가 실행하며 모델 사용량이 발생할 수 있습니다.',
  },
};

function lockReason(gate: WikiActionGate): string | undefined {
  if (gate.selected.kind !== 'main') return '위키 원장은 main checkout에서만 조작할 수 있습니다.';
  if (gate.readOnly) return readOnlyHint(gate.readOnlyReason ?? null) ?? '읽기 전용 모드입니다.';
  return undefined;
}

function failure(error: unknown, fallback: string): string {
  return error instanceof Error && error.message !== '' ? error.message : fallback;
}

// ---------------------------------------------------------------- 1.x migration banner

export function WikiV1MigrationBanner(props: {ledger: WikiLedgerSummary; gate: WikiActionGate; onSynced: () => void}) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!props.ledger.v1PendingMigration) return null;
  const lock = lockReason(props.gate);
  const sync = () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    syncTarget(props.gate.selected.targetId).then(
      () => { setBusy(false); setNotice('동기화 작업이 대기열에 등록되었습니다.'); props.onSynced(); },
      err => { setBusy(false); setError(failure(err, '동기화 요청에 실패했습니다.')); },
    );
  };
  return (
    <div class="wiki-ledger" role="status" aria-label="1.x 검수 큐 이관 대기">
      <Badge tone="amber">
        1.x 검수 큐 {formatCount(props.ledger.v1VerifyQueueCount)}건 이관 대기 · 동기화하면 위키 원장으로 옮겨 검수가 이어집니다
      </Badge>
      <button type="button" class="btn btn-sm btn-primary" disabled={lock !== undefined || busy} {...(lock !== undefined ? {title: lock} : {})} onClick={sync}>
        {busy ? '요청 중…' : '지금 동기화'}
      </button>
      {notice !== null ? <span class="action-feedback" role="status">{safeText(notice)}</span> : null}
      {error !== null ? <span class="inline-error">{safeText(error)}</span> : null}
    </div>
  );
}

// ---------------------------------------------------------------- verify badge

interface VerifyFields {
  verdict: string | null;
  result: string | null;
  jobState: string | null;
}

function badgeOf(fields: VerifyFields): {tone: Tone; label: string; title: string} {
  if (fields.jobState !== null && OPEN_JOB_STATES.includes(fields.jobState)) {
    return {tone: 'blue', label: '검수 대기', title: '검수 작업이 원장에서 대기 중이거나 진행 중입니다.'};
  }
  if (fields.verdict === 'fail') return {tone: 'red', label: '검수 실패', title: '마지막 검수가 원문과 어긋난다고 판정했습니다. 카드는 지워지지 않습니다.'};
  if (fields.verdict === 'inconclusive') return {tone: 'amber', label: '검수 보류', title: '마지막 검수가 판정을 내리지 못했습니다.'};
  if (fields.result === 'verified' || fields.verdict === 'pass') {
    return {tone: 'purple', label: '원장 불일치', title: '원장에는 검수 통과로 기록됐지만 카드 파일은 generated입니다.'};
  }
  return {tone: 'muted', label: '검수 이력 없음', title: '이 카드의 검수 기록이 원장에 없습니다.'};
}

export function WikiVerifyBadge(props: {status: WikiCardStatus; fields: VerifyFields}) {
  if (props.status !== 'generated') return null;
  const info = badgeOf(props.fields);
  return <Badge tone={info.tone} title={info.title}>{info.label}</Badge>;
}

// ---------------------------------------------------------------- status panel

function OutcomeRows({outcome}: {outcome: WikiVerifyOutcome | null}) {
  if (outcome === null) return <div class="muted">검수 이력이 없습니다.</div>;
  const rows: readonly [string, string][] = [
    ['verdict', outcome.verdict ?? '—'],
    ['result', outcome.result ?? '—'],
    ['jobState', outcome.jobState === null ? '—' : `${outcome.jobState}${outcome.jobReason === null ? '' : ` · ${outcome.jobReason}`}`],
    ['engine', outcome.engine ?? '—'],
    ['ts', outcome.ts === null ? '—' : formatClock(outcome.ts)],
  ];
  return (
    <div class="table-wrap wiki-frontmatter">
      <table>
        <tbody>
          {rows.map(([label, value]) => <tr key={label}><th>{label}</th><td class="mono">{safeText(value)}</td></tr>)}
          <tr>
            <th>reasons</th>
            <td>{outcome.reasons.length === 0 ? '—' : outcome.reasons.map((reason, index) => <div key={index}>{safeText(reason)}</div>)}</td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}

function previewer(kind: WikiCardActionKind) {
  return kind === 'reverify' ? previewWikiReverify : previewWikiRecompile;
}

function applier(kind: WikiCardActionKind) {
  return kind === 'reverify' ? applyWikiReverify : applyWikiRecompile;
}

interface PendingAction {
  kind: WikiCardActionKind;
  preview: WikiCardActionPreview;
}

function useCardAction(targetId: string, rel: string, onDone: () => void) {
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<PendingAction | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, [targetId, rel]);
  const open = (kind: WikiCardActionKind) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    previewer(kind)(targetId, rel).then(
      preview => { if (alive.current) { setBusy(false); setPending({kind, preview}); } },
      err => { if (alive.current) { setBusy(false); setError(failure(err, '미리보기에 실패했습니다.')); } },
    );
  };
  const confirm = () => {
    if (pending === null) return;
    setBusy(true);
    setError(null);
    applier(pending.kind)(targetId, rel, pending.preview.previewSha256).then(
      () => {
        if (!alive.current) return;
        setBusy(false);
        setNotice(`${ACTION_COPY[pending.kind].title} 작업이 원장 대기열에 등록되었습니다.`);
        setPending(null);
        onDone();
      },
      err => { if (alive.current) { setBusy(false); setError(failure(err, '요청에 실패했습니다.')); } },
    );
  };
  return {busy, pending, error, notice, open, confirm, cancel: () => { setPending(null); setError(null); }};
}

function ConfirmFor(props: {pending: PendingAction; busy: boolean; error: string | null; onConfirm: () => void; onCancel: () => void}) {
  const copy = ACTION_COPY[props.pending.kind];
  const preview = props.pending.preview;
  return (
    <ActionConfirmModal
      title={copy.title}
      description={copy.description}
      items={[
        {label: '카드', value: preview.targetPath},
        {label: '카드 상태', value: preview.cardStatus},
        {label: '원문', value: preview.staleReason ?? 'fresh'},
      ]}
      previewSha256={preview.previewSha256}
      warning="확인하면 LLM 호출이 포함된 작업이 대기열에 등록됩니다."
      confirmLabel={copy.confirm}
      busy={props.busy}
      error={props.error}
      onConfirm={props.onConfirm}
      onCancel={props.onCancel}
    />
  );
}

function isOpenJob(detail: WikiCardDetail): boolean {
  const state = detail.verifyOutcome?.jobState;
  return state !== null && state !== undefined && OPEN_JOB_STATES.includes(state);
}

function hasRemainingSource(detail: WikiCardDetail): boolean {
  return detail.staleReason !== 'source_deleted' || Object.keys(detail.frontmatter.sourceRevisions).length > 1;
}

function recompileEligible(detail: WikiCardDetail): boolean {
  return hasRemainingSource(detail) && (detail.stale || detail.verifyOutcome?.verdict === 'fail');
}

interface ButtonState {
  disabled: boolean;
  title: string | undefined;
}

function reverifyReason(detail: WikiCardDetail, lock: string | undefined): string | undefined {
  if (lock !== undefined) return lock;
  if (detail.stale) return '원문이 바뀐 카드는 원문 재추출로 갱신합니다.';
  if (isOpenJob(detail)) return '이미 검수 작업이 대기 중입니다.';
  return undefined;
}

function recompileReason(detail: WikiCardDetail, lock: string | undefined): string | undefined {
  if (lock !== undefined) return lock;
  if (!hasRemainingSource(detail)) return '인용한 원문 파일이 삭제되어 재추출할 수 없습니다.';
  if (!recompileEligible(detail)) return '원문이 바뀌었거나 검수가 실패한 카드에서 쓸 수 있습니다.';
  return undefined;
}

/** Why each action is unavailable (`title`) or undefined when it can run. */
function reverifyState(detail: WikiCardDetail, lock: string | undefined, busy: boolean): ButtonState {
  const why = reverifyReason(detail, lock);
  return {disabled: why !== undefined || busy, title: why};
}

function recompileState(detail: WikiCardDetail, lock: string | undefined, busy: boolean): ButtonState {
  const why = recompileReason(detail, lock);
  return {disabled: why !== undefined || busy, title: why};
}

function titleAttr(state: ButtonState) {
  return state.title === undefined ? {} : {title: state.title};
}

function outcomeFields(outcome: WikiVerifyOutcome | null): VerifyFields {
  return {verdict: outcome?.verdict ?? null, result: outcome?.result ?? null, jobState: outcome?.jobState ?? null};
}

function ActionButtons(props: {reverify: ButtonState; recompile: ButtonState; onOpen: (kind: WikiCardActionKind) => void}) {
  return (
    <div class="card-actions">
      <button type="button" class="btn btn-sm" disabled={props.reverify.disabled} {...titleAttr(props.reverify)} onClick={() => props.onOpen('reverify')}>
        다시 검수
      </button>
      <button type="button" class="btn btn-sm" disabled={props.recompile.disabled} {...titleAttr(props.recompile)} onClick={() => props.onOpen('recompile')}>
        원문 재추출
      </button>
    </div>
  );
}

function ReadOnlyUnlockLink({gate}: {gate: WikiActionGate}) {
  if (!gate.readOnly || gate.readOnlyReason !== 'preference' || gate.selected.kind !== 'main') return null;
  return (
    <a class="btn btn-sm" href={`#runtime?target=${encodeURIComponent(gate.selected.targetId)}`}>
      Runtime 설정에서 잠금 해제 →
    </a>
  );
}

function useBulkRecovery(targetId: string, onDone: () => void) {
  const [pending, setPending] = useState<WikiBulkActionPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);

  useLayoutEffect(() => {
    setPending(null);
    setBusy(false);
    setNotice(null);
    setError(null);
    // A target can be selected again while its previous request is pending.
    return () => { generation.current += 1; };
  }, [targetId]);

  const open = (kind: WikiCardActionKind) => {
    const requestGeneration = generation.current;
    setBusy(true);
    setNotice(null);
    setError(null);
    const call = kind === 'reverify' ? previewWikiBulkReverify : previewWikiBulkRecompile;
    call(targetId).then(
      preview => {
        if (requestGeneration !== generation.current) return;
        setBusy(false);
        setPending(preview);
      },
      err => {
        if (requestGeneration !== generation.current) return;
        setBusy(false);
        setError(failure(err, '일괄 복구 미리보기에 실패했습니다.'));
      },
    );
  };

  const confirm = async () => {
    if (pending === null) return;
    const requestGeneration = generation.current;
    setBusy(true);
    setError(null);
    const call = pending.action === 'reverify' ? applyWikiBulkReverify : applyWikiBulkRecompile;
    try {
      for (;;) {
        const res = await call(targetId, pending.previewSha256);
        if (requestGeneration !== generation.current) return;
        if ((res.remaining ?? 0) > 0) continue;
        setBusy(false);
        setPending(null);
        setNotice(`대기열 등록 ${formatCount(res.queued)}건 (기존 대기 ${formatCount(res.alreadyQueued)}건, 거절 ${formatCount(res.rejected)}건)`);
        onDone();
        return;
      }
    } catch (err) {
      if (requestGeneration !== generation.current) return;
      setBusy(false);
      setError(failure(err, '일괄 복구 요청에 실패했습니다.'));
    }
  };

  return {pending, busy, notice, error, open, confirm, cancel: () => !busy && (setPending(null), setError(null))};
}

function BulkConfirmModal(props: {
  pending: WikiBulkActionPreview | null;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  if (props.pending === null) return null;
  const copy = ACTION_COPY[props.pending.action];
  const description = props.pending.action === 'recompile'
    ? '대상 카드가 인용한 원문의 재추출 작업을 대기열에 등록합니다. 새로 생성된 카드는 자동 검수를 받을 수 있습니다.'
    : '대상 카드의 재검수 작업을 대기열에 등록합니다.';
  return (
    <ActionConfirmModal
      title={`${copy.title} (일괄 ${formatCount(props.pending.count)}건)`}
      description={description}
      items={[{label: '등록 대상 카드', value: `${formatCount(props.pending.count)}건`}]}
      {...(props.pending.sampleRels.length > 0 ? {listTitle: '대상 예시 (최대 20건)'} : {})}
      list={props.pending.sampleRels}
      previewSha256={props.pending.previewSha256}
      warning="작업이 실행되면 모델 사용량이 발생할 수 있습니다."
      confirmLabel={copy.confirm}
      busy={props.busy}
      error={props.error}
      onConfirm={props.onConfirm}
      onCancel={props.onCancel}
    />
  );
}

function BulkActionButton(props: {
  label: string;
  count: number;
  locked: boolean;
  lockTitle: string | undefined;
  busy: boolean;
  onClick: () => void;
}) {
  const disabled = props.locked || props.count === 0 || props.busy;
  const lockAttr = props.lockTitle ? {title: props.lockTitle} : {};
  return (
    <button type="button" class="btn btn-sm" disabled={disabled} {...lockAttr} onClick={props.onClick}>
      {props.label} ({formatCount(props.count)}건)
    </button>
  );
}

export function WikiGeneratedRecoveryBar(props: {
  summary: WikiGeneratedSummary | undefined;
  gate: WikiActionGate;
  onShowGenerated: () => void;
  onDone: () => void;
}) {
  const {summary, gate} = props;
  const bulk = useBulkRecovery(gate.selected.targetId, props.onDone);
  if (!summary || summary.total === 0) return null;
  const lock = lockReason(gate);
  return (
    <div class="wiki-recovery-bar" role="region" aria-label="generated 카드 일괄 복구">
      <div class="cell-badges">
        <button type="button" class="badge badge-amber badge-btn" onClick={props.onShowGenerated}>
          generated {formatCount(summary.total)}건 보기
        </button>
        <BulkActionButton
          label="일괄 다시 검수"
          count={summary.reverifyEligible}
          locked={lock !== undefined}
          lockTitle={lock}
          busy={bulk.busy}
          onClick={() => bulk.open('reverify')}
        />
        <BulkActionButton
          label="일괄 원문 재추출"
          count={summary.recompileEligible}
          locked={lock !== undefined}
          lockTitle={lock}
          busy={bulk.busy}
          onClick={() => bulk.open('recompile')}
        />
        <ReadOnlyUnlockLink gate={gate} />
      </div>
      {bulk.notice ? <div class="action-feedback" role="status">{safeText(bulk.notice)}</div> : null}
      {bulk.error && bulk.pending === null ? <div class="inline-error">{safeText(bulk.error)}</div> : null}
      <BulkConfirmModal pending={bulk.pending} busy={bulk.busy} error={bulk.error} onConfirm={bulk.confirm} onCancel={bulk.cancel} />
    </div>
  );
}

export function WikiVerifyStatusPanel(props: {detail: WikiCardDetail; gate: WikiActionGate; onActionDone: () => void}) {
  const {detail, gate} = props;
  const action = useCardAction(detail.targetId, detail.rel, props.onActionDone);
  if (detail.frontmatter.status !== 'generated') return null;
  const lock = lockReason(gate);
  return (
    <section class="wiki-block" aria-label="검수 상태">
      <div class="wiki-block-label">
        <WikiVerifyBadge status={detail.frontmatter.status} fields={outcomeFields(detail.verifyOutcome)} />
      </div>
      <OutcomeRows outcome={detail.verifyOutcome} />
      <ActionButtons
        reverify={reverifyState(detail, lock, action.busy)}
        recompile={recompileState(detail, lock, action.busy)}
        onOpen={action.open}
      />
      <ReadOnlyUnlockLink gate={gate} />
      {action.notice !== null ? <div class="action-feedback" role="status">{safeText(action.notice)}</div> : null}
      {action.error !== null && action.pending === null ? <div class="inline-error">{safeText(action.error)}</div> : null}
      {action.pending !== null
        ? <ConfirmFor pending={action.pending} busy={action.busy} error={action.error} onConfirm={action.confirm} onCancel={action.cancel} />
        : null}
    </section>
  );
}
