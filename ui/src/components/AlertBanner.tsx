import {useState} from 'preact/hooks';
import type {AlertBannerItem, AlertSeverity, SnapshotMeta} from '../api/types';
import type {SseStatus} from '../api/sse';
import {formatDuration, safeText} from '../text';
import {Badge, type Tone} from './Badge';

const TONE: Record<AlertSeverity, Tone> = {info: 'blue', warn: 'amber', error: 'red'};
const SEVERITY_RANK: Record<AlertSeverity, number> = {info: 0, warn: 1, error: 2};

/**
 * A stale snapshot has no note while the server rescans it in the background (it alerts only when
 * that fails); a server that may not write leaves the rescan to the button.
 */
const STALE_NOTE = {tone: 'amber' as Tone, text: '등록 정보가 오래되었습니다. 상태 재스캔으로 갱신할 수 있습니다.'};

const SNAPSHOT_NOTE: Partial<Record<SnapshotMeta['state'], {tone: Tone; text: string}>> = {
  absent: {tone: 'amber', text: '등록 정보가 없습니다. 온보딩된 프로젝트가 아직 없을 수 있습니다.'},
  busy: {tone: 'amber', text: '다른 작업이 등록 정보를 갱신하는 중입니다. 잠시 뒤 다시 읽습니다.'},
  recovery_required: {tone: 'red', text: '등록 정보 복구가 필요합니다.'},
};

/** Alert codes the snapshot note already explains, keyed by the snapshot state that covers them. */
function snapshotNoteFor(snapshot: SnapshotMeta | null): {tone: Tone; text: string} | undefined {
  if (snapshot === null) return undefined;
  if (snapshot.state === 'stale') return snapshot.autoRescan ? undefined : STALE_NOTE;
  return SNAPSHOT_NOTE[snapshot.state];
}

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
  registry_rescan_failed: '등록 정보를 자동으로 다시 읽지 못했습니다. 상태 재스캔으로 다시 시도할 수 있습니다.',
};

/** Codes whose server message is the whole notice (names, counts, cause and effect): shown as is. */
const SERVER_WORDED: ReadonlySet<string> = new Set([
  'view_preparing', 'laya_vector_resource_deferred', 'registry_rescan_failed', 'wiki_store_capacity_near',
  'prune_clock_ahead',
]);

export function describeAlertCode(code: string): string | null {
  const known = CODE_TEXT[code];
  if (known !== undefined) return known;
  if (code.startsWith('laya_vector_') && code.endsWith('_resource_deferred')) {
    return CODE_TEXT.laya_vector_resource_deferred ?? null;
  }
  if (code.startsWith('laya_vector_')) return '벡터 검색 경로에 문제가 있어 일부 recall이 축소된 경로로 동작했습니다.';
  return null;
}

interface AlertGroup {
  key: string;
  code: string;
  severity: AlertSeverity;
  items: AlertBannerItem[];
}

/** Server-worded notices stay one row per scope, each with its own path, count and severity. */
function groupKey(alert: AlertBannerItem): string {
  return SERVER_WORDED.has(alert.code) ? `${alert.code}@${scopeText(alert)}` : alert.code;
}

function groupAlerts(alerts: readonly AlertBannerItem[]): AlertGroup[] {
  const groups = new Map<string, AlertGroup>();
  for (const alert of alerts) {
    const key = groupKey(alert);
    const group = groups.get(key);
    if (group === undefined) {
      groups.set(key, {key, code: alert.code, severity: alert.severity, items: [alert]});
    } else {
      group.items.push(alert);
      if (SEVERITY_RANK[alert.severity] > SEVERITY_RANK[group.severity]) group.severity = alert.severity;
    }
  }
  return [...groups.values()];
}

function scopeText(alert: AlertBannerItem): string {
  switch (alert.scope.kind) {
    case 'global':
      return '전체';
    case 'install':
      return alert.scope.installId.slice(0, 8);
    case 'target':
      return alert.scope.targetId.slice(0, 8);
  }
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
    const scope = first.scope.kind === 'global' ? null : safeText(scopeText(first));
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
              <li key={`${scopeText(alert)}-${index}`}>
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

function RescanButton({onReconcile, reconciling}: {onReconcile: () => void; reconciling: boolean}) {
  return (
    <button type="button" class="btn btn-sm" onClick={onReconcile} disabled={reconciling}>
      {reconciling ? '재스캔 중…' : '상태 재스캔'}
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
  reconciling?: boolean;
}

export function AlertBanner({alerts, snapshot, sse, onReconcile, reconciling = false}: Props) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const snapshotNote = snapshotNoteFor(snapshot);
  const covered = snapshot === null ? undefined : COVERED_BY_SNAPSHOT[snapshot.state];
  const visible = covered === undefined ? alerts : alerts.filter(alert => alert.code !== covered);
  const groups = groupAlerts(visible);
  const draining = sse === 'draining';
  if (groups.length === 0 && snapshotNote === undefined && !draining && snapshot?.truncated !== true) return null;
  const worst = bannerTone(visible, snapshot, draining, snapshotNote !== undefined);
  const toggle = (key: string) => {
    const next = new Set(open);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    setOpen(next);
  };
  const rescan = onReconcile === undefined ? null : <RescanButton onReconcile={onReconcile} reconciling={reconciling} />;
  const rescanFailed = visible.some(alert => alert.code === 'registry_rescan_failed');
  return (
    <section class={`alert-banner alert-${worst}`} aria-label="경고">
      {draining
        ? <div class="alert-row"><Badge tone="red" title="server_draining">서버 종료 중</Badge><span>서버가 종료 중입니다. 다시 열려면 MemVane UI를 새로 실행하세요.</span></div>
        : null}
      {snapshotNote !== undefined
        ? (
          <div class="alert-row">
            <Badge tone={snapshotNote.tone} title={snapshot?.state ?? ''}>등록 정보</Badge>
            <span>{snapshotNote.text}</span>
            {snapshot?.state === 'absent' || snapshot?.state === 'stale' ? rescan : null}
          </div>
        )
        : null}
      {snapshot?.truncated === true
        ? <div class="alert-row"><Badge tone="amber" title="truncated">잘림</Badge><span>체크아웃이 {snapshot.maxRows}행 상한에서 잘렸습니다.</span></div>
        : null}
      {groups.map(group => (
        <GroupRow key={group.key} group={group} open={open.has(group.key)} onToggle={() => toggle(group.key)} />
      ))}
      {rescanFailed && rescan !== null ? <div class="alert-row">{rescan}</div> : null}
    </section>
  );
}
