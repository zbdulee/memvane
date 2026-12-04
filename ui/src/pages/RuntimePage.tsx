import {useEffect, useRef, useState} from 'preact/hooks';
import type {
  DiskUsageItem,
  GlobalSelectorState,
  InstallId,
  LearningCaptureSummary,
  LearningResponse,
  PromotionGate,
  ProviderProofState,
  ReadOnlyReason,
  RuntimeResponse,
  SharedWorkerState,
  UiPreferences,
  WakeQueueItem,
  WakeState,
} from '../api/types';
import {Badge, type Tone} from '../components/Badge';
import {CleanupActionPanel} from '../components/CleanupActionPanel';
import {
  GlobalSelectorCard,
  ProjectGlobalSelectorBanner,
  ProjectSelectorDisabledBanner,
  selectorReasonLabel,
} from '../components/GlobalSelectorSection';
import {LearningActionsPanel} from '../components/LearningActionsPanel';
import {ReadOnlyControl} from '../components/ReadOnlyControl';
import {SelectorTrainingLog, SelectorTrainingStatus, type LearningWorkState} from '../components/SelectorLearningStatus';
import {SelectorModelChoice} from '../components/SelectorModelChoice';
import {WakeResourceStatus} from '../components/WakeResourceStatus';
import {formatCount, formatDuration, safeText} from '../text';

/** `invariants` arrives only from the on-demand integrity check. */
export interface LearningInvariants {
  status: string;
  violations?: number;
  rules?: Record<string, number>;
  error?: string;
}

export type LearningView = LearningResponse & {invariants?: LearningInvariants | null};

export interface RuntimePageProps {
  /** Install of the selected checkout; null shows the runtime part only. */
  installId: InstallId | null;
  preferences: UiPreferences | null;
  readOnly?: boolean;
  readOnlyReason?: ReadOnlyReason | null | undefined;
  /** Seconds until the idle server stops itself once every window closes; null when unknown. */
  idleSecondsRemaining?: number | null;
  loadRuntime: () => Promise<RuntimeResponse>;
  /** Disk usage loads apart from the runtime snapshot; `refresh` asks the server to recompute. */
  loadDisk: (refresh?: boolean) => Promise<DiskUsageItem[]>;
  loadLearning: (installId: InstallId) => Promise<LearningView>;
  runLearningCheck: (installId: InstallId) => Promise<LearningView>;
  savePreferences: (changes: Partial<Pick<UiPreferences, 'autoOpenOnSessionStart' | 'feedbackCommentsEnabled'>>) => Promise<UiPreferences>;
}

type Load<T> = {state: 'loading'} | {state: 'ready'; value: T} | {state: 'failed'; message: string};

function failure(error: unknown): string {
  return error instanceof Error ? safeText(error.message) : '요청에 실패했습니다.';
}

// ---------------------------------------------------------------- wakes

const WAKE_STATE: Record<WakeState, {label: string; tone: Tone}> = {
  running: {label: '실행 중', tone: 'green'},
  waiting: {label: '실행 대기', tone: 'blue'},
  deferred_for_resources: {label: '자원 부족 보류', tone: 'amber'},
};

function untilText(iso: string | null, now: number): string | null {
  if (iso === null) return null;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return null;
  const seconds = Math.round((at - now) / 1000);
  if (seconds <= 0) return null;
  if (seconds < 60) return `${seconds}초`;
  if (seconds < 3600) return `약 ${Math.round(seconds / 60)}분`;
  return `약 ${Math.round(seconds / 3600)}시간`;
}

export function nextRunText(item: WakeQueueItem, now: number = Date.now()): string {
  if (item.state === 'running') return `${formatCount(item.attempt)}회차 진행 중`;
  const until = untilText(item.dueAt, now);
  if (item.deferrals > 0) {
    return `${until === null ? '곧' : `${until} 뒤`} 재시도 (${formatCount(item.deferrals)}회 미룸)`;
  }
  return until === null ? '곧 시작' : `${until} 뒤 시작 예정`;
}

function WakeTable({wakes}: {wakes: readonly WakeQueueItem[]}) {
  const now = Date.now();
  return (
    <section class="card">
      <div class="card-header">
        <div>
          <div class="card-title">백그라운드 작업 대기열</div>
          <p class="card-sub">색인·위키·학습 작업이 지금 무엇을 하고 언제 다시 도는지 보여 줍니다.</p>
        </div>
      </div>
      <WakeResourceStatus />
      {wakes.length === 0 ? (
        <div class="empty-note">대기 중인 작업이 없습니다.</div>
      ) : (
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>작업 종류</th>
                <th>대상 프로젝트</th>
                <th>현재 상태</th>
                <th>다음 실행 / 재시도</th>
              </tr>
            </thead>
            <tbody>
              {wakes.map((item, index) => (
                <tr key={`${item.kind}:${item.installId ?? ''}:${index}`}>
                  <td>{safeText(item.label)}</td>
                  <td>{item.projectName !== null
                    ? safeText(item.projectName)
                    : item.kind === 'global-selector' ? '계정 전역' : <span class="muted">—</span>}</td>
                  <td><Badge tone={WAKE_STATE[item.state].tone}>{WAKE_STATE[item.state].label}</Badge></td>
                  <td>{nextRunText(item, now)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p class="card-sub">
        실행 중: 지금 처리하는 작업 · 실행 대기: 예정 시각이 되면 시작 · 자원 부족 보류: CPU·메모리 여유가 생길 때까지 미룸
      </p>
    </section>
  );
}

// ---------------------------------------------------------------- resident

const PROOF_STATE: Record<ProviderProofState['state'], {label: string; tone: Tone}> = {
  proved: {label: '등록 정보 확인됨', tone: 'green'},
  attestation_invalid: {label: '자동 재확인 대기', tone: 'amber'},
  unavailable: {label: '상태 확인 불가', tone: 'muted'},
};

function embeddingModelName(modelId: string): string {
  return (modelId.split('/').pop() || modelId).replace(/\.gguf$/i, '');
}

function ResidentCard(props: {
  workers: readonly SharedWorkerState[];
  proofs: readonly ProviderProofState[];
  installId: InstallId | null;
}) {
  const proofs = props.installId === null ? props.proofs : props.proofs.filter(p => p.installId === props.installId);
  const models = [...new Set(proofs.flatMap(proof => proof.modelId ? [proof.modelId] : []))];
  const multipleModels = models.length > 1;
  return (
    <section class="card">
      <div class="card-header">
        <div>
          <div class="card-title">의미 검색 엔진</div>
          <p class="card-sub">
            임베딩 모델 · {multipleModels ? `${models.length}종` : models[0]
              ? <strong title={safeText(models[0])}>{safeText(embeddingModelName(models[0]))}</strong>
              : '확인 불가'}
          </p>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>프로젝트</th>
              {multipleModels && <th>임베딩 모델</th>}
              <th>모델 확인 상태</th>
              <th>다음 확인</th>
            </tr>
          </thead>
          <tbody>
            {proofs.length === 0 ? (
              <tr><td colSpan={3} class="muted">확인할 프로젝트가 없습니다.</td></tr>
            ) : (
              proofs.map(proof => (
                <tr key={proof.installId}>
                  <td>{safeText(proof.projectName || '이름 확인 불가')}</td>
                  {multipleModels && <td>{proof.modelId
                    ? <span title={safeText(proof.modelId)}>{safeText(embeddingModelName(proof.modelId))}</span>
                    : '—'}</td>}
                  <td><Badge tone={PROOF_STATE[proof.state].tone}>{PROOF_STATE[proof.state].label}</Badge></td>
                  <td>{proof.reproofInSeconds === null ? '—' : formatDuration(proof.reproofInSeconds)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>공유 워커</th>
              <th>상태</th>
              <th>PID</th>
              <th>번들 버전</th>
            </tr>
          </thead>
          <tbody>
            {props.workers.length === 0 ? (
              <tr><td colSpan={4} class="muted">기록된 공유 워커가 없습니다.</td></tr>
            ) : (
              props.workers.map(worker => (
                <tr key={worker.socket}>
                  <td class="mono">{safeText(worker.socket)}</td>
                  <td>{worker.running ? <Badge tone="green">실행 중</Badge> : <Badge tone="muted">멈춤</Badge>}</td>
                  <td>{worker.pid === null ? '—' : String(worker.pid)}</td>
                  <td>{worker.bundleVersion === null ? '—' : safeText(worker.bundleVersion)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------- disk

const BYTE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB'] as const;

export function formatBytes(bytes: number): string {
  let value = Math.max(0, bytes);
  let unit = 0;
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? value : value.toFixed(1)} ${BYTE_UNITS[unit]}`;
}

function DiskCard({loadDisk, readOnly}: {loadDisk: RuntimePageProps['loadDisk']; readOnly: boolean}) {
  const [disk, setDisk] = useState<Load<DiskUsageItem[]>>({state: 'loading'});
  const ticketRef = useRef(0);

  const run = (refresh: boolean) => {
    const ticket = ++ticketRef.current;
    setDisk({state: 'loading'});
    loadDisk(refresh).then(
      value => ticket === ticketRef.current && setDisk({state: 'ready', value}),
      (reason: unknown) => ticket === ticketRef.current && setDisk({state: 'failed', message: failure(reason)}),
    );
  };

  useEffect(() => {
    run(false);
    return () => {
      ticketRef.current += 1;
    };
  }, [loadDisk]);

  const total = disk.state === 'ready' ? disk.value.reduce((sum, item) => sum + item.bytes, 0) : null;
  return (
    <section class="card" aria-label="디스크 사용량">
      <div class="card-header">
        <div>
          <div class="card-title">디스크 사용량</div>
          <p class="card-sub">MemVane가 이 계정에 둔 상태와 런타임의 크기입니다. 링크는 따라가지 않습니다.</p>
        </div>
        <div class="card-actions">
          {total !== null && total > 0 ? <span class="card-sub mono">합계 {formatBytes(total)}</span> : null}
          <button type="button" class="btn btn-sm" disabled={disk.state === 'loading'} onClick={() => run(true)}>
            {disk.state === 'loading' ? '계산 중…' : '다시 계산'}
          </button>
        </div>
      </div>
      {disk.state === 'loading' ? <div class="empty-note" role="status">디스크 사용량을 계산하는 중…</div> : null}
      {disk.state === 'failed' ? <div class="inline-error">디스크 사용량을 계산하지 못했습니다: {disk.message}</div> : null}
      {disk.state === 'ready' && disk.value.length === 0 ? <div class="empty-note">집계할 디렉터리가 없습니다.</div> : null}
      {disk.state === 'ready' && disk.value.length > 0 ? (
        <div class="table-wrap">
          <table>
            <tbody>
              {disk.value.map(item => (
                <tr key={item.label}>
                  <td>{safeText(item.label)}</td>
                  <td class="cell-action mono num">{formatBytes(item.bytes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      <CleanupActionPanel readOnly={readOnly} onCleaned={() => run(true)} />
    </section>
  );
}

function CommentsModeControl({preferences, savePreferences, onError}: {
  preferences: UiPreferences | null;
  savePreferences: RuntimePageProps['savePreferences'];
  onError: (msg: string | null) => void;
}) {
  const [saving, setSaving] = useState(false);
  const enabled = preferences?.feedbackCommentsEnabled === true;
  const toggle = (next: boolean) => {
    setSaving(true);
    onError(null);
    savePreferences({feedbackCommentsEnabled: next}).then(
      () => setSaving(false),
      (reason: unknown) => { onError(failure(reason)); setSaving(false); },
    );
  };
  return (
    <>
      <div class="setting-row">
        <label title="feedbackCommentsEnabled">
          <input
            type="checkbox"
            checked={enabled}
            disabled={preferences === null || saving}
            onChange={event => toggle((event.currentTarget as HTMLInputElement).checked)}
          />{' '}
          UI 피드백 코멘트 모드 (MemVane 개발용)
        </label>
        {saving ? <span class="muted">저장 중…</span> : null}
      </div>
      <p class="card-sub">
        켜면 상단에 요소 찍기·코멘트 드로어가 표시되어 MemVane UI 수정 요청을 남기고 에이전트(ui comments)가 읽어 반영할 수 있습니다. 기본값은 꺼짐입니다.
      </p>
    </>
  );
}

function SettingsCard(props: {
  preferences: UiPreferences | null;
  readOnlyReason: ReadOnlyReason | null;
  idleSecondsRemaining: number | null;
  savePreferences: RuntimePageProps['savePreferences'];
}) {
  const [autoOpen, setAutoOpen] = useState<boolean | null>(props.preferences?.autoOpenOnSessionStart ?? null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setAutoOpen(props.preferences?.autoOpenOnSessionStart ?? null);
  }, [props.preferences?.autoOpenOnSessionStart]);

  const toggle = (next: boolean) => {
    setSaving(true);
    setError(null);
    props.savePreferences({autoOpenOnSessionStart: next}).then(
      saved => {
        setAutoOpen(saved.autoOpenOnSessionStart);
        setSaving(false);
      },
      (reason: unknown) => {
        setError(failure(reason));
        setSaving(false);
      },
    );
  };

  return (
    <section class="card" aria-label="대시보드 설정">
      <div class="card-header">
        <div>
          <div class="card-title">대시보드 설정</div>
          <p class="card-sub">이 계정의 MemVane 대시보드 동작입니다.</p>
        </div>
      </div>
      <div class="setting-row">
        <label title="autoOpenOnSessionStart">
          <input
            type="checkbox"
            checked={autoOpen === true}
            disabled={autoOpen === null || saving}
            onChange={event => toggle((event.currentTarget as HTMLInputElement).checked)}
          />{' '}
          세션 시작 시 대시보드 자동으로 열기
        </label>
        {saving ? <span class="muted">저장 중…</span> : null}
      </div>
      <p class="card-sub">
        온보딩된 프로젝트의 세션이 시작될 때 대시보드가 닫혀 있으면 한 창만 엽니다. 쿨다운
        {props.preferences === null ? '' : ` ${formatCount(props.preferences.autoOpenCooldownMinutes)}분`} 안에는 다시 열지 않습니다.
      </p>
      {props.idleSecondsRemaining === null ? null : (
        <p class="card-sub" title="모든 창이 닫힌 뒤 서버가 스스로 종료하기까지 남은 시간">
          유휴 자동 종료까지 <span class="mono">{formatDuration(props.idleSecondsRemaining)}</span>
        </p>
      )}
      {error === null ? null : <div class="inline-error">{error}</div>}
      <ReadOnlyControl readOnlyReason={props.readOnlyReason} />
      <CommentsModeControl
        preferences={props.preferences}
        savePreferences={props.savePreferences}
        onError={setError}
      />
    </section>
  );
}

// ---------------------------------------------------------------- learning

const GATE_TEXT: Record<PromotionGate['code'], {title: string; meaning: string}> = {
  candidateTrain: {title: '학습용 편집 사례', meaning: '후보 모델 학습에 쓰는 Teacher 정답 사례'},
  candidateEval: {title: '검증용 편집 사례', meaning: '학습에 쓰지 않고 정확도 평가에만 쓰는 홀드아웃 사례'},
  candidateEvalNonEmpty: {title: '카드 선택 정답 사례', meaning: '관련 카드 주입이 정답인 검증 사례'},
  candidateEvalEmpty: {title: '비선택 정답 사례', meaning: '카드를 넣지 않는 것이 정답인 검증 사례(과주입 방지)'},
};

function percent(value: number | null): string {
  return value === null ? '—' : `${(value * 100).toFixed(1)}%`;
}

function GateRow({gate}: {gate: PromotionGate}) {
  const text = GATE_TEXT[gate.code];
  const done = gate.current !== null && gate.current >= gate.required;
  return (
    <div class="kpi-box">
      <div class="kpi-label kpi-label-wrap">
        <span>{text.title}</span>
        <span class="mono kpi-code">{gate.code}</span>
      </div>
      <div class="kpi-value">
        {gate.current === null ? '—' : formatCount(gate.current)}<span class="kpi-unit"> / {formatCount(gate.required)}</span>
      </div>
      {gate.current === null ? null
        : <progress max={gate.required} value={Math.min(gate.current, gate.required)} aria-label={text.title} />}
      <div class="kpi-foot">
        {done ? <Badge tone="green">충족</Badge> : null}
        <span>{text.meaning}</span>
      </div>
    </div>
  );
}

function MetricChip({label, code, value}: {label: string; code: string; value: number | null}) {
  return (
    <div class="metric-chip" title={code}>
      <span class="metric-chip-label">{label}</span>
      <span class="metric-chip-value mono">{percent(value)}</span>
    </div>
  );
}

function Invariants({value}: {value: LearningInvariants | null}) {
  if (value === null) return <div class="inline-error">무결성 점검 결과를 읽지 못했습니다.</div>;
  if (value.status !== 'checked') {
    return <div class="empty-note">무결성 점검: {safeText(value.status)}{value.error === undefined ? '' : ` (${safeText(value.error)})`}</div>;
  }
  const rules = Object.entries(value.rules ?? {}).filter(([, count]) => count > 0);
  return (
    <div class="kpi-foot">
      {value.violations === 0 ? (
        <Badge tone="green">위반 0건</Badge>
      ) : (
        <Badge tone="red">위반 {formatCount(value.violations ?? 0)}건</Badge>
      )}
      {rules.map(([rule, count]) => (
        <span key={rule} class="mono">{safeText(rule)}: {formatCount(count)}</span>
      ))}
    </div>
  );
}

const FIRST_TRAIN_TARGET = 100;

function GoldCollectionProgress({goldCases}: {goldCases: number}) {
  const collected = Math.min(goldCases, FIRST_TRAIN_TARGET);
  const targetMet = goldCases >= FIRST_TRAIN_TARGET;
  return (
    <div class="kpi-box" aria-label="첫 후보 학습 수집 진행도">
      <div class="kpi-label kpi-label-wrap">
        <span>첫 후보 모델 학습까지 정답 사례 수집</span>
        <span class="mono kpi-code">gold {targetMet ? '≥' : '<'} {FIRST_TRAIN_TARGET}</span>
      </div>
      <div class="kpi-value">
        {formatCount(collected)}<span class="kpi-unit"> / {formatCount(FIRST_TRAIN_TARGET)}</span>
      </div>
      <progress max={FIRST_TRAIN_TARGET} value={collected} aria-label="정답 사례 수집 진행도" />
      <div class="kpi-foot">
        <span>{targetMet
          ? `현재 프로젝트 기본 정책의 유효 학습 사례 ${formatCount(FIRST_TRAIN_TARGET)}건 기준을 충족했습니다. 모델 교체에는 별도 평가 기준이 적용됩니다.`
          : `현재 프로젝트 기본 정책은 유효한 학습용 편집 Recall 정답 사례 ${formatCount(FIRST_TRAIN_TARGET)}건을 기준으로 첫 학습을 시작합니다. 모델 교체에는 별도 평가 기준이 적용됩니다.`}</span>
      </div>
    </div>
  );
}

function CaptureFunnelSummary({summary, partial = false}: {
  summary: LearningCaptureSummary | null | undefined;
  partial?: boolean;
}) {
  if (!summary) return partial ? <div class="cell-sub">최근 7일 편집 사례 기록을 읽을 수 없습니다.</div> : null;
  const chips: {label: string; count: number; tone: Tone; title: string}[] = [
    {label: '저장됨', count: summary.stored, tone: 'green', title: '편집 학습 사례로 저장된 건수'},
    {label: 'worktree 분기', count: summary.editViewDiverged, tone: summary.editViewDiverged > 0 ? 'amber' : 'muted',
     title: 'edit_view_diverged: worktree view가 main 게시 head와 달라 제외됨'},
    {label: 'view 준비 중', count: summary.viewPreparing, tone: 'muted', title: 'view_preparing: worktree view 미준비로 제외됨'},
    {label: 'throttle', count: summary.throttled, tone: 'muted', title: 'skip_throttled: 짧은 간격 연속 편집 제외'},
    {label: 'dot 경로', count: summary.dotPath, tone: 'muted', title: 'skip_dot_path: 숨김/설정 경로 편집 제외'},
    {label: '짧은 편집', count: summary.shortEdit, tone: 'muted', title: 'skip_short_edit: 최소 길이 미만 편집 제외'},
    {label: '프로젝트 밖', count: summary.outsideProject, tone: 'muted', title: 'skip_outside_project: 프로젝트 외부 경로 편집 제외'},
    {label: '기타 제외', count: summary.otherSkipped, tone: 'muted', title: '그 밖의 사유로 수집에서 제외된 건수'},
  ];
  return (
    <div class="capture-funnel" aria-label="최근 7일 편집 사례 수집 요약">
      <div class="cell-sub">
        최근 {formatCount(summary.windowDays)}일 편집 사례 수집·제외 현황{partial ? ' · 읽은 기록만 집계' : ''}
      </div>
      <div class="cell-badges">
        {chips.map(chip => (
          <Badge key={chip.label} tone={chip.tone} title={chip.title}>
            {chip.label} {formatCount(chip.count)}
          </Badge>
        ))}
      </div>
    </div>
  );
}

function TeacherCalls({rows, partial}: {rows: LearningView['teacher']; partial: boolean}) {
  if (rows.length === 0) return null;
  return (
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Teacher 호스트</th>
            <th>최근 24시간 라벨링 호출{partial ? ' · 읽은 기록만 집계' : ''}</th>
            <th>라벨링 대기</th>
            <th>대기 사유</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr key={row.host}>
              <td>{row.host}</td>
              <td>{formatCount(row.callsToday)}</td>
              <td>{formatCount(row.queued ?? 0)}</td>
              <td>{row.waitingReason === null ? '—' : <span class="mono">{safeText(row.waitingReason)}</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ProjectCollectionResults({view, globalState, globalWake, wakesObserved}: {
  view: LearningView;
  globalState: GlobalSelectorState | null;
  globalWake: WakeQueueItem | null;
  wakesObserved: boolean;
}) {
  const disabled = view.selectorScope === 'disabled';
  return (
    <>
      {disabled ? (
        <ProjectSelectorDisabledBanner reason={view.selectorReason} globalState={globalState} />
      ) : (
        <ProjectGlobalSelectorBanner
          state={globalState}
          projectCheckpoint={view.projectCheckpoint ?? null}
          wake={globalWake}
          wakesObserved={wakesObserved}
          wakeRunText={globalWake === null ? null : nextRunText(globalWake)}
        />
      )}
      <div class="kpi-foot">
        <span>
          수집된 정답 사례 {view.goldCases === null ? '—' : `${formatCount(view.goldCases)}건`}
        </span>
        <span>
          사례 {formatCount(view.caseRows)} / {formatCount(view.caseRowsCap)} 순환 보관
        </span>
      </div>
      <CaptureFunnelSummary summary={view.captureSummary} partial={view.learningEventCoverage?.capture7dPartial === true} />
      <TeacherCalls rows={view.teacher} partial={view.learningEventCoverage?.teacher24hPartial === true} />
      {view.invariants === undefined ? null : <Invariants value={view.invariants} />}
    </>
  );
}

function CheckpointLabel({model}: {model: string | null}) {
  if (model === null) return <>없음 (기본 순위)</>;
  if (model === 'base') return <>기본 모델</>;
  return <span class="mono">{safeText(model)}</span>;
}

function ProjectScopedLearningResults({installId, view, onModelApplied}: {
  installId: InstallId;
  view: LearningView;
  onModelApplied: () => void;
}) {
  const waitingFirstTrain = view.goldCases !== null && view.gates.every(gate => gate.current === null);
  const projectModel = view.projectCheckpoint ?? view.checkpoint;
  return (
    <>
      {view.selectorReason ? <p class="card-sub">{selectorReasonLabel(view.selectorReason)}</p> : null}
      {waitingFirstTrain ? <GoldCollectionProgress goldCases={view.goldCases as number} /> : null}
      <div class="kpi-grid">
        {view.gates.map(gate => <GateRow key={gate.code} gate={gate} />)}
      </div>
      <div class="kpi-foot">
        <span>활성 체크포인트 <CheckpointLabel model={projectModel} /></span>
        <span>사례 {formatCount(view.caseRows)} / {formatCount(view.caseRowsCap)} 순환 보관</span>
        {view.goldCases === null ? null : <span>정답 사례 {formatCount(view.goldCases)}건</span>}
      </div>
      <CaptureFunnelSummary summary={view.captureSummary} partial={view.learningEventCoverage?.capture7dPartial === true} />
      {view.manualSelectionAllowed === true ? (
        <SelectorModelChoice installId={installId} checkpoint={projectModel} onApplied={onModelApplied} />
      ) : null}
      <div class="metric-chips" aria-label="평가 지표">
        <MetricChip label="정확 일치율" code="exactRate" value={view.metrics.exactRate} />
        <MetricChip label="카드 F1" code="microF1" value={view.metrics.microF1} />
        <MetricChip label="기본 순위 기준선" code="rankExactRate" value={view.metrics.rankExactRate} />
      </div>
      <TeacherCalls rows={view.teacher} partial={view.learningEventCoverage?.teacher24hPartial === true} />
      {view.invariants === undefined ? null : <Invariants value={view.invariants} />}
      <SelectorTrainingLog history={view.trainingHistory} />
    </>
  );
}

function LearningCardBody(props: {
  installId: InstallId;
  learning: Load<LearningView>;
  workState: LearningWorkState;
  globalSelector: GlobalSelectorState | null;
  globalWake: WakeQueueItem | null;
  wakesObserved: boolean;
  readOnly: boolean;
  onApplied: () => void;
}) {
  const {installId, learning, workState, globalSelector, globalWake, wakesObserved, readOnly, onApplied} = props;
  if (learning.state === 'loading') return <div class="empty-note">불러오는 중…</div>;
  if (learning.state === 'failed') return <div class="inline-error">{learning.message}</div>;
  const view = learning.value;
  const isProjectScoped = view.selectorScope === 'project';
  const mergedGlobal = view.globalSelector ?? globalSelector;
  return (
    <>
      {isProjectScoped ? <SelectorTrainingStatus state={workState} progress={view.trainingProgress} /> : null}
      <LearningActionsPanel
        installId={installId}
        teacherEnabled={view.teacherEnabled !== false}
        readOnly={readOnly}
        allowRollback={view.manualSelectionAllowed === true}
        onApplied={onApplied}
      />
      {isProjectScoped ? (
        <ProjectScopedLearningResults installId={installId} view={view} onModelApplied={onApplied} />
      ) : (
        <ProjectCollectionResults
          view={view}
          globalState={mergedGlobal}
          globalWake={globalWake}
          wakesObserved={wakesObserved}
        />
      )}
    </>
  );
}

function LearningCard(props: {
  installId: InstallId;
  workState: LearningWorkState;
  globalSelector: GlobalSelectorState | null;
  globalWake: WakeQueueItem | null;
  wakesObserved: boolean;
  readOnly: boolean;
} & Pick<RuntimePageProps, 'loadLearning' | 'runLearningCheck'>) {
  const [learning, setLearning] = useState<Load<LearningView>>({state: 'loading'});
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [modelRevision, setModelRevision] = useState(0);
  const ticketRef = useRef(0);
  const checkRunning = useRef(false);
  const {installId, loadLearning, runLearningCheck, workState} = props;

  useEffect(() => {
    let live = true;
    let pending = false;
    const refresh = () => {
      if (document.hidden || pending || checkRunning.current) return;
      pending = true;
      const ticket = ++ticketRef.current;
      loadLearning(installId).then(
        value => {
          if (!live || ticket !== ticketRef.current) return;
          setLearning(previous => {
            const invariants = previous.state === 'ready' ? previous.value.invariants : undefined;
            return {state: 'ready', value: invariants === undefined ? value : {...value, invariants}};
          });
        },
        (reason: unknown) => {
          if (live && ticket === ticketRef.current) setLearning({state: 'failed', message: failure(reason)});
        },
      ).finally(() => { pending = false; });
    };
    refresh();
    const timer = workState === 'running' ? window.setInterval(refresh, 5000) : undefined;
    document.addEventListener('visibilitychange', refresh);
    return () => {
      live = false;
      if (timer !== undefined) window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [installId, loadLearning, workState, modelRevision]);

  const check = () => {
    const ticket = ++ticketRef.current;
    checkRunning.current = true;
    setChecking(true);
    setCheckError(null);
    runLearningCheck(installId).then(
      value => {
        if (ticket !== ticketRef.current) return;
        checkRunning.current = false;
        setLearning({state: 'ready', value});
        setChecking(false);
      },
      (reason: unknown) => {
        if (ticket !== ticketRef.current) return;
        checkRunning.current = false;
        setCheckError(failure(reason));
        setChecking(false);
      },
    );
  };

  const isProjectScoped = learning.state === 'ready' && learning.value.selectorScope === 'project';
  const title = isProjectScoped ? '학습(Selector) 모니터' : '프로젝트 학습 수집 내역';
  const subtitle = isProjectScoped
    ? '프로젝트 전용(explicit/synthetic) Selector 경로의 승격 조건과 평가 지표입니다.'
    : '이 프로젝트의 편집 사례 수집과 Teacher 라벨링 현황입니다. 모델 학습과 교체는 계정 전역 Selector가 관리합니다.';

  return (
    <section class="card">
      <div class="card-header">
        <div>
          <div class="card-title">{title}</div>
          <p class="card-sub">{subtitle}</p>
        </div>
        <div class="card-actions">
          <button type="button" class="btn btn-sm" disabled={checking || learning.state !== 'ready'} onClick={check}>
            {checking ? '점검 중…' : '무결성 점검 실행'}
          </button>
        </div>
      </div>
      <LearningCardBody
        installId={installId}
        learning={learning}
        workState={workState}
        globalSelector={props.globalSelector}
        globalWake={props.globalWake}
        wakesObserved={props.wakesObserved}
        readOnly={props.readOnly}
        onApplied={() => setModelRevision(previous => previous + 1)}
      />
      {checkError === null ? null : <div class="inline-error">{checkError}</div>}
    </section>
  );
}

// ---------------------------------------------------------------- page


function learningWorkState(runtime: Load<RuntimeResponse>, installId: InstallId | null): LearningWorkState {
  if (runtime.state !== 'ready' || !runtime.value.wakesObserved) return 'unknown';
  return runtime.value.wakes.find(item => item.kind === 'learning' && item.installId === installId)?.state ?? 'idle';
}

function globalSelectorWake(runtime: Load<RuntimeResponse>): WakeQueueItem | null {
  if (runtime.state !== 'ready') return null;
  return runtime.value.wakes.find(item => item.kind === 'global-selector') ?? null;
}

function RuntimeSnapshot({runtime, installId}: {runtime: Load<RuntimeResponse>; installId: InstallId | null}) {
  if (runtime.state === 'loading') {
    return <section class="card"><div class="empty-note">런타임 상태를 불러오는 중…</div></section>;
  }
  if (runtime.state === 'failed') {
    return <div class="inline-error">{runtime.message}</div>;
  }
  return (
    <>
      <WakeTable wakes={runtime.value.wakes} />
      <ResidentCard workers={runtime.value.sharedWorkers} proofs={runtime.value.proofs} installId={installId} />
    </>
  );
}

export function RuntimePage(props: RuntimePageProps) {
  const [runtime, setRuntime] = useState<Load<RuntimeResponse>>({state: 'loading'});
  const {loadRuntime} = props;

  useEffect(() => {
    let live = true;
    const refresh = () => {
      if (document.hidden) return;
      loadRuntime().then(
        value => live && setRuntime({state: 'ready', value}),
        (reason: unknown) => live && setRuntime({state: 'failed', message: failure(reason)}),
      );
    };
    loadRuntime().then(
      value => live && setRuntime({state: 'ready', value}),
      (reason: unknown) => live && setRuntime({state: 'failed', message: failure(reason)}),
    );
    document.addEventListener('visibilitychange', refresh);
    return () => {
      live = false;
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [loadRuntime]);

  const isReadOnly = props.readOnly !== false;
  const workState = learningWorkState(runtime, props.installId);
  const globalWake = globalSelectorWake(runtime);
  const wakesObserved = runtime.state === 'ready' && runtime.value.wakesObserved;
  const globalState = runtime.state === 'ready' ? (runtime.value.globalSelector ?? null) : null;
  const globalRunning = globalWake?.state === 'running';

  useEffect(() => {
    if (!globalRunning) return;
    let live = true;
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      loadRuntime().then(
        value => live && setRuntime({state: 'ready', value}),
        () => {},
      );
    }, 5000);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, [globalRunning, loadRuntime]);

  return (
    <>
      <RuntimeSnapshot runtime={runtime} installId={props.installId} />
      {props.installId === null ? (
        <GlobalSelectorCard
          state={globalState}
          wake={globalWake}
          wakesObserved={wakesObserved}
          wakeRunText={globalWake === null ? null : nextRunText(globalWake)}
        />
      ) : (
        <LearningCard
          key={props.installId}
          installId={props.installId}
          workState={workState}
          globalSelector={globalState}
          globalWake={globalWake}
          wakesObserved={wakesObserved}
          readOnly={isReadOnly}
          loadLearning={props.loadLearning}
          runLearningCheck={props.runLearningCheck}
        />
      )}
      <DiskCard loadDisk={props.loadDisk} readOnly={isReadOnly} />
      <SettingsCard
        preferences={props.preferences}
        readOnlyReason={props.readOnlyReason ?? null}
        idleSecondsRemaining={props.idleSecondsRemaining ?? null}
        savePreferences={props.savePreferences}
      />
    </>
  );
}
