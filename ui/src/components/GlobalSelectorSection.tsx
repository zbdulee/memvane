import type {
  GlobalSelectorCycle,
  GlobalSelectorPointer,
  GlobalSelectorPolicy,
  GlobalSelectorState,
  WakeQueueItem,
} from '../api/types';
import {formatClock, formatCount, safeText} from '../text';
import {globalSelectorJobStatus, globalSelectorRetryDetail, globalSelectorRetryLabel} from '../globalSelectorRetry';
import {Badge, type Tone} from './Badge';

const DEFAULT_POLICY: GlobalSelectorPolicy = {
  minFreshGold: 1,
  checkIntervalSeconds: 10800,
  idleRequired: true,
};

const CYCLE_STATUS_LABEL: Record<string, string> = {
  training: '학습 중',
  trained: '학습 완료',
  applied: '적용 완료',
  failed: '실패',
  deferred: '상태 확인 대기',
  blocked: '학습 중단',
  superseded: '대체됨',
  rejected: '미적용',
};

const PHASE_LABEL: Record<string, string> = {
  intent: '전환 준비',
  prepared: '로드 검증 완료',
  pointer_committed: '포인터 교체 중',
  rolling_back: '기존 모델 복원 중',
  activated: '활성화 완료',
  rejected: '미적용',
};

type StatusView = {tone: Tone; label: string; detail: string | null};

export function localDateString(iso: string | null | undefined, fallback?: string | null): string | null {
  if (typeof iso === 'string' && iso !== '') {
    const at = new Date(iso);
    if (!Number.isNaN(at.getTime())) {
      const y = at.getFullYear();
      const m = String(at.getMonth() + 1).padStart(2, '0');
      const d = String(at.getDate()).padStart(2, '0');
      return `${y}-${m}-${d}`;
    }
  }
  return typeof fallback === 'string' && fallback !== '' ? fallback : null;
}

export function formatGlobalModelName(
  cycleId: string,
  completedAt: string | null | undefined,
  fallbackDate?: string | null,
): string {
  const day = localDateString(completedAt, fallbackDate);
  return day === null ? safeText(cycleId) : `${safeText(cycleId)} (${safeText(day)})`;
}

export function formatCheckInterval(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return '3시간';
  if (seconds % 3600 === 0) return `${formatCount(seconds / 3600)}시간`;
  if (seconds >= 3600) return `${(seconds / 3600).toFixed(1)}시간`;
  return `${formatCount(Math.max(1, Math.round(seconds / 60)))}분`;
}

function phaseText(phase: string): string {
  return PHASE_LABEL[phase] ?? safeText(phase);
}

function statusFromWake(wake: WakeQueueItem, runText: string): StatusView {
  if (wake.state === 'running') {
    return {tone: 'green', label: '전역 학습 실행 중', detail: runText};
  }
  if (wake.state === 'deferred_for_resources') {
    return {tone: 'amber', label: '자원 부족으로 보류', detail: runText};
  }
  return {tone: 'blue', label: '점검 예약됨', detail: runText};
}

const IDLE: StatusView = {tone: 'muted', label: '유휴 대기', detail: '새 정답 사례가 쌓이면 점검을 예약합니다.'};

function statusFromState(state: GlobalSelectorState | null | undefined, wakesObserved: boolean): StatusView {
  if (!wakesObserved) {
    return {tone: 'muted', label: '대기열 확인 불가', detail: null};
  }
  const current = state?.currentJob;
  if (!current) return IDLE;
  const job = globalSelectorJobStatus(current, safeText(current.cycleId), formatClock);
  if (job?.stopped) return {tone: 'amber', label: job.label, detail: job.detail};
  // No wake is queued while a retry waits: the ledger holds its time.
  if (job !== undefined) {
    return {tone: 'amber', label: job.label,
            detail: globalSelectorRetryDetail(current.retryAt, safeText(current.cycleId), formatClock)};
  }
  if (['queued', 'trained'].includes(current.status)) {
    return {tone: 'blue', label: '점검 예약됨', detail: safeText(current.cycleId)};
  }
  return IDLE;
}

function statusForScheduledWake(state: GlobalSelectorState | null | undefined, wake: WakeQueueItem, runText: string | null): StatusView {
  const current = state?.currentJob;
  const job = globalSelectorJobStatus(current, runText, formatClock);
  if (job !== undefined) {
    return {tone: 'amber', label: job.label, detail: job.detail ?? (job.stopped && current ? safeText(current.cycleId) : null)};
  }
  return statusFromWake(wake, runText ?? '예정됨');
}

function globalStatus(
  state: GlobalSelectorState | null | undefined,
  wake: WakeQueueItem | null,
  wakesObserved: boolean,
  runText: string | null,
): StatusView {
  if (wake?.state === 'running') return statusFromWake(wake, runText ?? '진행 중');
  const pending = state?.pending ?? null;
  if (pending !== null) {
    return {tone: 'blue', label: '모델 전환 진행 중', detail: `${safeText(pending.cycle_id)} · ${phaseText(pending.phase)}`};
  }
  if (wake !== null) return statusForScheduledWake(state, wake, runText);
  return statusFromState(state, wakesObserved);
}

function ActiveModelSummary({active, projectCheckpoint}: {
  active: GlobalSelectorPointer | null;
  projectCheckpoint?: string | null;
}) {
  if (active === null) {
    const fallback = projectCheckpoint && projectCheckpoint !== 'base'
      ? `프로젝트 포인터(${safeText(projectCheckpoint)}) 사용`
      : '기본 모델 사용 중';
    return (
      <div class="kpi-box">
        <div class="kpi-label"><span>활성 전역 모델</span></div>
        <div class="kpi-value">없음</div>
        <div class="kpi-foot">
          <span>{fallback} · 첫 전역 학습이 로드 검증을 통과하면 즉시 전환됩니다.</span>
        </div>
      </div>
    );
  }
  const label = formatGlobalModelName(active.cycle_id, active.completedAt, active.completedDate);
  const dateText = localDateString(active.completedAt, active.completedDate);
  return (
    <div class="kpi-box">
      <div class="kpi-label kpi-label-wrap">
        <span>활성 전역 모델</span>
        {dateText === null ? null : <span class="mono kpi-code">학습일 {safeText(dateText)}</span>}
      </div>
      <div class="kpi-value mono global-model-name" title={safeText(active.cycle_id)}>{label}</div>
      <div class="kpi-foot">
        <span>학습 완료 {formatClock(active.completedAt)}</span>
        <span>기여 프로젝트 {formatCount(active.contributingProjects.length)}개</span>
        <span>학습 사례 {formatCount(active.caseCount)}건</span>
      </div>
    </div>
  );
}

function PolicySummaryBox({policy, schedule}: {
  policy: GlobalSelectorPolicy;
  schedule: GlobalSelectorState['schedule'];
}) {
  const cadence = formatCheckInterval(schedule?.checkIntervalSeconds ?? policy.checkIntervalSeconds);
  return (
    <div class="kpi-box">
      <div class="kpi-label kpi-label-wrap">
        <span>전역 학습 정책 · 점검 주기</span>
        <span class="mono kpi-code">{cadence} 간격</span>
      </div>
      <div class="kpi-value">새 정답 {formatCount(policy.minFreshGold)}건 이상</div>
      <div class="kpi-foot">
        <span>{policy.idleRequired ? '유휴·자원 조건 충족 시 자동 학습' : '자동 학습'}</span>
        <span>로드 검증 후 즉시 교체</span>
      </div>
    </div>
  );
}

function ScheduleSummaryBox({schedule}: {schedule: GlobalSelectorState['schedule']}) {
  return (
    <div class="kpi-box">
      <div class="kpi-label"><span>점검 · 학습 일정</span></div>
      <div class="kpi-value">{schedule?.nextCheckAt ? formatClock(schedule.nextCheckAt) : '대기 중'}</div>
      <div class="kpi-foot">
        <span>최근 점검 {formatClock(schedule?.lastCheckAt)}</span>
        <span>최근 학습 {formatClock(schedule?.lastTrainedAt)}</span>
      </div>
    </div>
  );
}

function cycleLabel(row: GlobalSelectorCycle): string {
  return row.completedAt ? formatGlobalModelName(row.cycleId, row.completedAt, row.completedDate) : safeText(row.cycleId);
}

function RecentGlobalCycles({cycles}: {cycles: readonly GlobalSelectorCycle[]}) {
  return (
    <details class="selector-training-history">
      <summary>최근 전역 학습 이력 · {formatCount(cycles.length)}건</summary>
      {cycles.length === 0 ? (
        <p class="card-sub">기록된 전역 학습 회차가 없습니다.</p>
      ) : (
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>모델명 (학습일)</th>
                <th>상태</th>
                <th>시작 시각</th>
                <th>완료 시각</th>
              </tr>
            </thead>
            <tbody>
              {cycles.map(row => (
                <tr key={row.cycleId}>
                  <td class="mono">{cycleLabel(row)}</td>
                  <td>{globalSelectorRetryLabel(row.status) ?? CYCLE_STATUS_LABEL[row.status] ?? safeText(row.status)}</td>
                  <td>{formatClock(row.startedAt)}</td>
                  <td>{formatClock(row.completedAt ?? row.finishedAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </details>
  );
}

function UnreadableNotice({state}: {state: GlobalSelectorState | null | undefined}) {
  if (state?.status !== 'unreadable') return null;
  const suffix = state.error ? ` (${safeText(state.error)})` : '';
  return <div class="inline-error">전역 Selector 상태를 읽지 못했습니다{suffix}.</div>;
}

export function GlobalSelectorCard(props: {
  state: GlobalSelectorState | null | undefined;
  wake: WakeQueueItem | null;
  wakesObserved: boolean;
  wakeRunText: string | null;
}) {
  const {state, wake, wakesObserved, wakeRunText} = props;
  const policy = state?.policy ?? DEFAULT_POLICY;
  const status = globalStatus(state, wake, wakesObserved, wakeRunText);
  const active = state?.active ?? null;
  const schedule = state?.schedule ?? null;
  const cycles = state?.recentCycles ?? [];
  return (
    <section class="card" aria-label="전역 Selector">
      <div class="card-header">
        <div>
          <div class="card-title">전역 Selector (계정 공용 모델)</div>
          <p class="card-sub">
            로컬 계정의 기본 등록 프로젝트가 하나의 활성 Selector 모델을 공유합니다. 새 정답 사례가 {formatCount(policy.minFreshGold)}건
            이상이면 {formatCheckInterval(policy.checkIntervalSeconds)} 간격으로 유휴·자원 상태를 확인해 학습하고 로드 검증 뒤 즉시 교체합니다.
          </p>
        </div>
      </div>
      <div class="selector-training-status">
        <Badge tone={status.tone}>{status.label}</Badge>
        {status.detail === null ? null : <span class="card-sub">{status.detail}</span>}
      </div>
      <UnreadableNotice state={state} />
      <div class="global-selector-grid">
        <ActiveModelSummary active={active} />
        <PolicySummaryBox policy={policy} schedule={schedule} />
        <ScheduleSummaryBox schedule={schedule} />
      </div>
      <RecentGlobalCycles cycles={cycles} />
      <p class="card-sub">
        프로젝트별 편집 사례 수집 내역과 Teacher 라벨링 현황은 사이드바에서 프로젝트를 선택하면 확인할 수 있습니다.
      </p>
    </section>
  );
}

function BannerActiveMeta({active, projectCheckpoint}: {
  active: GlobalSelectorPointer | null;
  projectCheckpoint: string | null;
}) {
  if (active === null) {
    return (
      <div class="kpi-foot">
        <span>활성 모델 <strong>없음 (기본 모델 사용 중)</strong></span>
        {projectCheckpoint ? <span>프로젝트 포인터 <span class="mono">{safeText(projectCheckpoint)}</span></span> : null}
      </div>
    );
  }
  const modelText = formatGlobalModelName(active.cycle_id, active.completedAt, active.completedDate);
  const dateText = localDateString(active.completedAt, active.completedDate);
  return (
    <div class="kpi-foot">
      <span>활성 모델 <strong class="mono">{modelText}</strong></span>
      {dateText === null ? null : <span>학습일 {safeText(dateText)}</span>}
      <span>학습 완료 {formatClock(active.completedAt)}</span>
      <span>기여 프로젝트 {formatCount(active.contributingProjects.length)}개 · 사례 {formatCount(active.caseCount)}건</span>
    </div>
  );
}

const SELECTOR_REASON_TEXT: Record<string, string> = {
  profile_settings_changed: '프로젝트 설정이 승인된 학습 프로필과 달라 Recall에서 Selector를 사용하지 않습니다.',
  selector_disabled: '프로젝트 학습 프로필이 비활성 상태입니다.',
  no_namespace: '이 프로젝트의 학습 네임스페이스가 아직 준비되지 않았습니다.',
  unreadable: '프로젝트 학습 상태를 읽지 못했습니다.',
  global_selector_opted_out: '프로젝트 설정(globalSelector: false)으로 전역 Selector 사용이 해제되었습니다.',
  global_model_incompatible: '전역 모델의 입력 뷰 또는 기반 모델이 이 프로젝트와 달라 프로젝트 포인터를 사용합니다.',
  renewal_reapproval_required: '학습 승인과 수락 프로필이 서로 맞지 않아 전역 Selector 학습에서 제외되었습니다.',
};

export function selectorReasonLabel(reason: string | null | undefined): string {
  if (!reason) return '현재 Recall에서 Selector를 사용하지 않고 기본 순위로 응답합니다.';
  return SELECTOR_REASON_TEXT[reason] ?? `사유 코드: ${safeText(reason)}`;
}

export function ProjectSelectorDisabledBanner(props: {
  reason: string | null | undefined;
  globalState: GlobalSelectorState | null | undefined;
}) {
  const active = props.globalState?.active ?? null;
  const globalName = active === null ? null : formatGlobalModelName(active.cycle_id, active.completedAt, active.completedDate);
  return (
    <div class="global-selector-banner" aria-label="Selector 비활성 안내">
      <div class="selector-training-status">
        <Badge tone="amber">Selector 비활성</Badge>
        <span class="card-sub">{selectorReasonLabel(props.reason)}</span>
      </div>
      <div class="kpi-foot">
        <span>적용 모델 <strong>없음 (기본 순위 사용)</strong></span>
        {globalName === null ? null : <span>계정 전역 모델(미적용) <span class="mono">{globalName}</span></span>}
      </div>
    </div>
  );
}

export function ProjectGlobalSelectorBanner(props: {
  state: GlobalSelectorState | null | undefined;
  projectCheckpoint: string | null;
  wake: WakeQueueItem | null;
  wakesObserved: boolean;
  wakeRunText: string | null;
}) {
  const {state, projectCheckpoint, wake, wakesObserved, wakeRunText} = props;
  const policy = state?.policy ?? DEFAULT_POLICY;
  const status = globalStatus(state, wake, wakesObserved, wakeRunText);
  return (
    <div class="global-selector-banner" aria-label="적용 중인 전역 Selector 모델">
      <div class="selector-training-status">
        <Badge tone="blue">계정 전역 Selector 사용</Badge>
        <Badge tone={status.tone}>{status.label}</Badge>
        {status.detail === null ? null : <span class="card-sub">{status.detail}</span>}
      </div>
      <BannerActiveMeta active={state?.active ?? null} projectCheckpoint={projectCheckpoint} />
      <div class="kpi-foot">
        <span>
          정책: 새 정답 {formatCount(policy.minFreshGold)}건 이상 · {formatCheckInterval(policy.checkIntervalSeconds)} 간격 유휴 점검 · Recall 시 이 프로젝트의 카드만 후보로 사용
        </span>
      </div>
    </div>
  );
}
