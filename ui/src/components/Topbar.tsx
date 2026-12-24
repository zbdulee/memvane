import type {SessionMeta, TabId, WorktreeNode} from '../api/types';
import type {SseStatus} from '../api/sse';
import {navigate, TABS} from '../router';
import {formatDuration, safeText} from '../text';
import {Badge, type Tone} from './Badge';
import {branchText, isDormant} from '../checkoutState';

interface Props {
  tab: TabId;
  selected: WorktreeNode | null;
  projectName: string | null;
  session: SessionMeta | null;
  sse: SseStatus;
  idleSecondsRemaining: number | null;
  latestInstalledVersion: string | null;
  upgrading: boolean;
  onUpgrade: () => void;
  commentsEnabled: boolean;
  openCommentCount: number;
  commentsOpen: boolean;
  picking: boolean;
  onToggleComments: () => void;
  onTogglePick: () => void;
}

const SSE_LABEL: Record<SseStatus, {tone: Tone; label: string; title: string}> = {
  connecting: {tone: 'muted', label: 'Connecting', title: '실시간 스트림 연결 중'},
  leader: {tone: 'muted', label: 'Leader', title: '이 탭이 실시간 스트림을 유지하고 다른 탭에 전달합니다'},
  follower: {tone: 'muted', label: 'Follower', title: '다른 탭이 유지하는 실시간 스트림을 받습니다'},
  reconnecting: {tone: 'amber', label: 'Reconnecting', title: '실시간 스트림 재연결 중'},
  draining: {tone: 'red', label: 'Draining', title: '서버가 종료 중입니다. 자동 재연결을 멈췄습니다'},
  rate_limited: {tone: 'red', label: 'Stream limit', title: '동시 스트림 한도를 넘어 자동 재연결을 멈췄습니다'},
  unauthorized: {tone: 'red', label: 'Signed out', title: '세션이 만료되었습니다. 새 링크로 다시 여세요'},
};

function ProjectBreadcrumb({selected, projectName}: Pick<Props, 'selected' | 'projectName'>) {
  return (
    <nav class="breadcrumb" aria-label="선택한 대상">
      {selected === null
        ? <strong>All Projects</strong>
        : (
          <>
            {selected.kind === 'worktree' && projectName !== null
              ? <><span>{safeText(projectName)}</span><span aria-hidden="true">›</span></>
              : null}
            <strong>{safeText(selected.name)}</strong>
            <span>{selected.kind === 'main' ? 'main' : 'worktree'}</span>
            <span class={isDormant(selected) ? undefined : 'mono'}>{safeText(branchText(selected))}</span>
          </>
        )}
    </nav>
  );
}

function ReadOnlyBadge({session}: {session: SessionMeta | null}) {
  if (session === null) return null;
  if (!session.isInstalledPluginCache) {
    return <span class="topbar-mode" title="설치된 플러그인 캐시가 아닌 개발 체크아웃에서 실행 중">Read-Only (Dev Checkout)</span>;
  }
  if (session.readOnly) {
    return <span class="topbar-mode" title="변경 기능이 잠겨 있습니다 (이유는 Runtime 탭에서 확인)">Read-Only</span>;
  }
  return null;
}

function TopbarUpgradeButton({version, upgrading, onUpgrade}: {version: string | null; upgrading: boolean; onUpgrade: () => void}) {
  if (!version) return null;
  return (
    <button
      type="button"
      class="btn btn-sm btn-primary"
      disabled={upgrading}
      onClick={onUpgrade}
      title="새로 설치된 번들로 대시보드 서버를 다시 시작합니다"
    >
      {upgrading ? '전환 중…' : `v${safeText(version)} 재시작`}
    </button>
  );
}

function TopbarCommentControls(props: {
  enabled: boolean;
  picking: boolean;
  commentsOpen: boolean;
  openCommentCount: number;
  onTogglePick: () => void;
  onToggleComments: () => void;
}) {
  if (!props.enabled) return null;
  return (
    <>
      <button
        type="button"
        class={`btn btn-sm${props.picking ? ' btn-primary' : ''}`}
        data-ui-comments-chrome="true"
        onClick={props.onTogglePick}
      >
        {props.picking ? '선택 취소' : '요소 선택'}
      </button>
      <button
        type="button"
        class={`btn btn-sm${props.commentsOpen ? ' active' : ''}`}
        data-ui-comments-chrome="true"
        onClick={props.onToggleComments}
      >
        {props.openCommentCount > 0 ? `코멘트 (${props.openCommentCount})` : '코멘트'}
      </button>
    </>
  );
}

export function Topbar(props: Props) {
  const {tab, selected, projectName, session, sse, idleSecondsRemaining} = props;
  const sseLabel = SSE_LABEL[sse];
  // The idle countdown changes every second, so it stays in the tooltip instead of the bar.
  const sseTitle = idleSecondsRemaining === null
    ? sseLabel.title
    : `${sseLabel.title}\n모든 창이 닫힌 뒤 서버 자동 종료까지 ${formatDuration(idleSecondsRemaining)}`;
  return (
    <header class="topbar">
      <div class="topbar-left">
        <div class="brand">MemVane</div>
        <nav class="tab-nav" aria-label="화면">
          {TABS.map(item => (
            <button
              key={item.id}
              type="button"
              class={`tab-btn${item.id === tab ? ' active' : ''}`}
              aria-current={item.id === tab ? 'page' : undefined}
              onClick={() => navigate({tab: item.id, target: selected?.targetId ?? null})}
            >
              {item.label}
            </button>
          ))}
        </nav>
        {tab !== 'settings' && <ProjectBreadcrumb selected={selected} projectName={projectName} />}
      </div>
      <div class="topbar-right">
        <Badge tone={sseLabel.tone} title={sseTitle}>SSE {sseLabel.label}</Badge>
        {session !== null ? <span class="mono" title="서버 번들 버전">v{safeText(session.bundleVersion)}</span> : null}
        <TopbarUpgradeButton version={props.latestInstalledVersion} upgrading={props.upgrading} onUpgrade={props.onUpgrade} />
        <ReadOnlyBadge session={session} />
        <TopbarCommentControls
          enabled={props.commentsEnabled}
          picking={props.picking}
          commentsOpen={props.commentsOpen}
          openCommentCount={props.openCommentCount}
          onTogglePick={props.onTogglePick}
          onToggleComments={props.onToggleComments}
        />
      </div>
    </header>
  );
}
