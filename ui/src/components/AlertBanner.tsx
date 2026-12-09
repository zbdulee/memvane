import {useState} from 'preact/hooks';
import type {AlertBannerItem, AlertSeverity, SnapshotMeta} from '../api/types';
import type {SseStatus} from '../api/sse';
import {formatDuration, safeText} from '../text';
import {type AlertGroup, groupAlerts, scopeKey, scopeText, SERVER_WORDED} from '../alertGroups';
import type {RescanMode} from '../overviewRefresh';
import {Badge, type Tone} from './Badge';

const TONE: Record<AlertSeverity, Tone> = {info: 'blue', warn: 'amber', error: 'red'};

const SNAPSHOT_NOTE: Partial<Record<SnapshotMeta['state'], {tone: Tone; text: string}>> = {
  stale: {tone: 'amber', text: '등록 정보가 오래되었습니다. 상태 재스캔으로 갱신할 수 있습니다.'},
  absent: {tone: 'amber', text: '등록 정보가 없습니다. 온보딩된 프로젝트가 아직 없을 수 있습니다.'},
  busy: {tone: 'amber', text: '다른 작업이 등록 정보를 갱신하는 중입니다. 잠시 뒤 다시 읽습니다.'},
  recovery_required: {tone: 'red', text: '등록 정보 복구가 필요합니다.'},
};

/** Alert codes the snapshot note already explains, keyed by the snapshot state that covers them. */
const COVERED_BY_SNAPSHOT: Partial<Record<SnapshotMeta['state'], string>> = {
  absent: 'registry_absent',
  busy: 'registry_busy',
  recovery_required: 'registry_recovery_required',
};

const CODE_TEXT: Record<string, string> = {
  laya_vector_selected_provider_preparing: '임베딩 provider를 준비하는 중이라 일부 recall이 키워드 검색만 사용했습니다.',
  laya_vector_selected_provider_start_failed: '임베딩 provider를 시작하지 못해 recall이 키워드 검색으로 대체되었습니다.',
  needs_extractor: '문서 추출기가 없어 일부 원문을 색인하지 못했습니다.',
  candidate_storage_full: '학습 후보 저장 공간이 가득 차 새 사례를 보관하지 못했습니다.',
  selected_recall_settings_changed: 'recall 설정이 바뀌어 선택된 색인을 다시 봉인해야 합니다.',
  reader_settings_resealing: 'reader 설정을 다시 봉인하는 중입니다.',
  worker_attestation_unavailable: '임베딩 워커 증명을 확인할 수 없습니다.',
  attestation_invalid: '임베딩 provider 증명이 맞지 않아 자동 재증명을 기다립니다.',
  view_preparing: '연결 worktree의 위키 view를 준비하는 중이라 그 체크아웃의 recall은 아직 컨텍스트를 주지 않습니다.',
  laya_vector_resource_deferred: '머신 부하가 높아 일부 recall이 벡터 대신 키워드 검색만 사용했습니다.',
  view_preparing_unchecked: '연결 worktree의 recall이 위키 view 준비 중이라 컨텍스트 없이 끝났습니다.',
  view_check_partial: '상태 재스캔이 연결 worktree 일부만 확인했습니다.',
};

export function describeAlertCode(code: string): string | null {
  const known = CODE_TEXT[code];
  if (known !== undefined) return known;
  if (code.startsWith('laya_vector_') && code.endsWith('_resource_deferred')) {
    return CODE_TEXT.laya_vector_resource_deferred ?? null;
  }
  if (code.startsWith('laya_vector_')) return '벡터 검색 경로에 문제가 있어 일부 recall이 축소된 경로로 동작했습니다.';
  return null;
}

function retryText(alert: AlertBannerItem) {
  return alert.retryInSeconds !== null
    ? <span class="muted mono">자동 재시도 {formatDuration(alert.retryInSeconds)} 뒤</span>
    : null;
}

const SEVERITY_LABEL: Record<AlertSeverity, string> = {info: '안내', warn: '경고', error: '오류'};

interface GroupWords {
  label: string;
  text: string;
  /** The single alert's own message under a shared description (e.g. its 24-hour count). */
  detail: string | null;
  /** The raw code beside a shared description; server-worded notices leave it to the badge title. */
  rawCode: string | null;
  /** The install or checkout a server-worded notice belongs to. */
  scope: string | null;
}

function groupWords(group: AlertGroup, first: AlertBannerItem): GroupWords {
  const description = describeAlertCode(group.code);
  const message = safeText(first.message);
  if (SERVER_WORDED.has(group.code)) {
    // One server-worded notice reads as is; a group of them leads with the shared description.
    const text = group.items.length > 1 ? description ?? message : message;
    // A target notice names its path; an install's shows the install's short id.
    const scope = first.scope.kind === 'install' ? safeText(scopeText(first)) : null;
    return {label: SEVERITY_LABEL[group.severity], text, detail: null, rawCode: null, scope};
  }
  if (description === null) return {label: safeText(group.code), text: message, detail: null, rawCode: null, scope: null};
  const detail = group.items.length === 1 && first.message !== group.code ? message : null;
  return {label: SEVERITY_LABEL[group.severity], text: description, detail, rawCode: safeText(group.code), scope: null};
}

function GroupRow({group, open, onToggle}: {group: AlertGroup; open: boolean; onToggle: () => void}) {
  const first = group.items[0];
  if (first === undefined) return null;
  const words = groupWords(group, first);
  const many = group.items.length > 1;
  return (
    <div class="alert-group">
      <div class="alert-row">
        <Badge tone={TONE[group.severity]} title={safeText(group.code)}>{words.label}</Badge>
        {words.scope !== null ? <span class="mono muted" title="범위">{words.scope}</span> : null}
        <span>{words.text}</span>
        {words.detail !== null ? <span class="muted">{words.detail}</span> : null}
        {words.rawCode !== null ? <span class="alert-code mono" title="원시 코드">{words.rawCode}</span> : null}
        {many ? <Badge tone="muted" mono>×{group.items.length}</Badge> : retryText(first)}
        {many
          ? (
            <button type="button" class="btn btn-sm" aria-expanded={open} onClick={onToggle}>
              {open ? '접기' : '펼치기'}
            </button>
          )
          : null}
      </div>
      {many && open
        ? (
          <ul class="alert-items">
            {group.items.map((alert, index) => (
              <li key={`${scopeKey(alert)}-${index}`}>
                <span class="mono muted">{safeText(scopeText(alert))}</span>
                <span>{safeText(alert.message)}</span>
                {retryText(alert)}
              </li>
            ))}
          </ul>
        )
        : null}
    </div>
  );
}

function RescanButton({onReconcile, rescanMode}: {onReconcile: () => void; rescanMode: RescanMode | null}) {
  return (
    <button type="button" class="btn btn-sm" onClick={onReconcile} disabled={rescanMode !== null}>
      {rescanMode === 'manual' ? '재스캔 중…' : '상태 재스캔'}
    </button>
  );
}

/** Red for errors, blue when every row is information, amber otherwise. */
function bannerTone(visible: readonly AlertBannerItem[], snapshot: SnapshotMeta | null, draining: boolean,
  noted: boolean): 'error' | 'warn' | 'info' {
  if (draining || snapshot?.state === 'recovery_required' || visible.some(alert => alert.severity === 'error')) {
    return 'error';
  }
  const onlyInfo = !noted && snapshot?.truncated !== true && visible.every(alert => alert.severity === 'info');
  return onlyInfo ? 'info' : 'warn';
}

interface Props {
  alerts: readonly AlertBannerItem[];
  snapshot: SnapshotMeta | null;
  sse: SseStatus;
  onReconcile?: () => void;
  rescanMode?: RescanMode | null;
  showStaleNotice?: boolean;
  /** Why the last rescan was refused (a hot -journal, another rescan running). */
  rescanNotice?: string | null;
}

/** Notices that the rescan button answers: an unchecked or partly checked set of linked worktrees. */
const RESCAN_CODES: ReadonlySet<string> = new Set(['view_preparing_unchecked', 'view_check_partial']);

function RescanNotice({text}: {text: string}) {
  return <div class="alert-row"><Badge tone="amber" title="rescan_refused">재스캔 보류</Badge><span>{safeText(text)}</span></div>;
}

/** Snapshot states whose note carries the rescan button. */
const NOTE_RESCAN: ReadonlySet<SnapshotMeta['state']> = new Set(['absent', 'stale']);

function SnapshotNote({snapshot, rescan}: {snapshot: SnapshotMeta | null; rescan: preact.ComponentChild}) {
  const note = snapshot === null ? undefined : SNAPSHOT_NOTE[snapshot.state];
  if (snapshot === null || note === undefined) return null;
  return (
    <div class="alert-row">
      <Badge tone={note.tone} title={snapshot.state}>등록 정보</Badge>
      <span>{note.text}</span>
      {NOTE_RESCAN.has(snapshot.state) ? rescan : null}
    </div>
  );
}

function DrainingRow() {
  return <div class="alert-row"><Badge tone="red" title="server_draining">서버 종료 중</Badge><span>서버가 종료 중입니다. 다시 열려면 MemVane UI를 새로 실행하세요.</span></div>;
}

function TruncatedRow({maxRows}: {maxRows: number}) {
  return <div class="alert-row"><Badge tone="amber" title="truncated">잘림</Badge><span>체크아웃이 {maxRows}행 상한에서 잘렸습니다.</span></div>;
}

function useToggles(): [ReadonlySet<string>, (key: string) => void] {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = (key: string) => {
    const next = new Set(open);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    setOpen(next);
  };
  return [open, toggle];
}

function alertsForSnapshot(alerts: readonly AlertBannerItem[], state: SnapshotMeta['state'] | undefined) {
  const covered = state === undefined ? undefined : COVERED_BY_SNAPSHOT[state];
  return covered === undefined ? alerts : alerts.filter(alert => alert.code !== covered);
}

export function AlertBanner({alerts, snapshot, sse, onReconcile, rescanMode = null, rescanNotice = null,
  showStaleNotice = false}: Props) {
  const [open, toggle] = useToggles();
  const state = snapshot?.state;
  const noted = state !== undefined && SNAPSHOT_NOTE[state] !== undefined && (state !== 'stale' || showStaleNotice);
  const visible = alertsForSnapshot(alerts, state);
  const groups = groupAlerts(visible);
  const draining = sse === 'draining';
  const truncated = snapshot?.truncated === true;
  if (groups.length === 0 && !noted && !draining && !truncated && rescanNotice === null) return null;
  const worst = bannerTone(visible, snapshot, draining, noted || rescanNotice !== null);
  const rescan = onReconcile === undefined ? null : <RescanButton onReconcile={onReconcile} rescanMode={rescanMode} />;
  // The note already carries the button for an absent or stale registry.
  const rescanAsked = !(noted && NOTE_RESCAN.has(state)) && visible.some(alert => RESCAN_CODES.has(alert.code));
  return (
    <section class={`alert-banner alert-${worst}`} aria-label="경고">
      {draining ? <DrainingRow /> : null}
      {noted ? <SnapshotNote snapshot={snapshot} rescan={rescan} /> : null}
      {truncated && snapshot !== null ? <TruncatedRow maxRows={snapshot.maxRows} /> : null}
      {groups.map(group => (
        <GroupRow key={group.key} group={group} open={open.has(group.key)} onToggle={() => toggle(group.key)} />
      ))}
      {rescanNotice !== null ? <RescanNotice text={rescanNotice} /> : null}
      {rescanAsked && rescan !== null ? <div class="alert-row">{rescan}</div> : null}
    </section>
  );
}
