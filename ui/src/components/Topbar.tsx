import type {SessionMeta, TabId, WorktreeNode} from '../api/types';
import type {SseStatus} from '../api/sse';
import {navigate, TABS} from '../router';
import {formatDuration, safeText} from '../text';
import type {Theme} from '../theme';
import {Dot, type Tone} from './Badge';
import {branchText, isDormant} from '../checkoutState';

interface Props {
  tab: TabId;
  selected: WorktreeNode | null;
  projectName: string | null;
  session: SessionMeta | null;
  sse: SseStatus;
  idleSecondsRemaining: number | null;
  theme: Theme;
  onToggleTheme: () => void;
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
  leader: {tone: 'green', label: 'Leader', title: '이 탭이 실시간 스트림을 유지하고 다른 탭에 전달합니다'},
  follower: {tone: 'blue', label: 'Follower', title: '다른 탭이 유지하는 실시간 스트림을 받습니다'},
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
            <span class="badge badge-muted">{selected.kind === 'main' ? 'main' : 'worktree'}</span>
            <span class={`badge badge-muted${isDormant(selected) ? '' : ' mono'}`}>{safeText(branchText(selected))}</span>
          </>
        )}
    </nav>
  );
}

function ReadOnlyBadge({session}: {session: SessionMeta | null}) {
  if (session === null) return null;
  if (!session.isInstalledPluginCache) {
    return <span class="pill pill-warn" title="설치된 플러그인 캐시가 아닌 개발 체크아웃에서 실행 중">Read-Only (Dev Checkout)</span>;
  }
  if (session.readOnly) {
    return <span class="pill pill-warn" title="쓰기 제어가 잠겨 있습니다 (Runtime 탭에서 변경 가능)">Read-Only</span>;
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
      title="새로 설치된 번들로 대시보드 서버를 재기동합니다"
    >
      {upgrading ? '전환 중…' : `v${safeText(version)} 재기동`}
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
        {props.picking ? '찍기 취소' : '요소 찍기'}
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
  const {tab, selected, projectName, session, sse, idleSecondsRemaining, theme, onToggleTheme} = props;
  const sseLabel = SSE_LABEL[sse];
  // The idle countdown changes every second, so it stays in the tooltip instead of the bar.
  const sseTitle = idleSecondsRemaining === null
    ? sseLabel.title
    : `${sseLabel.title}\n모든 창이 닫힌 뒤 서버 자동 종료까지 ${formatDuration(idleSecondsRemaining)}`;
  return (
    <header class="topbar">
      <div class="topbar-left">
        <div class="brand">
          <span class="brand-mark" aria-hidden="true">M</span>
          <span>MemVane</span>
        </div>
        {tab !== 'settings' && <ProjectBreadcrumb selected={selected} projectName={projectName} />}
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
      </div>
      <div class="topbar-right">
        <span class="pill" title={sseTitle}><Dot tone={sseLabel.tone} />SSE {sseLabel.label}</span>
        {session !== null ? <span class="pill mono" title="서버 번들 버전">v{safeText(session.bundleVersion)}</span> : null}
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
        <button type="button" class="btn btn-sm" onClick={onToggleTheme} aria-label="테마 전환">
          {theme === 'dark' ? '라이트 테마' : '다크 테마'}
        </button>
      </div>
    </header>
  );
}
