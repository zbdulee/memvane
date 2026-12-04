import {useMemo, useState} from 'preact/hooks';
import type {ProjectGroup, ReadOnlyReason, TabId, TargetId, WorktreeNode} from '../api/types';
import {
  CHECKOUT_STATE,
  DORMANT_TOGGLE_TITLE,
  branchText,
  dormantToggleLabel,
  dotTone,
  indexCleanupDetails,
  isDormant,
  isServable,
  pathLossDetails,
  shownNodes,
  stateTitle,
  unservableTitle,
} from '../checkoutState';
import {useShowDormant} from '../dormantPref';
import {navigate} from '../router';
import {allNodes} from '../scope';
import {formatClock, safeText} from '../text';
import {Badge, Dot, type Tone} from './Badge';
import {ProjectMenuControl, type ProjectMenuFeedback} from './ProjectMenuControl';

interface Props {
  projects: readonly ProjectGroup[];
  tab: TabId;
  selected: TargetId | null;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  onSynced: () => void;
  onRestored: () => void;
  /** True until the first overview answer arrives; distinguishes "loading" from "no projects". */
  loading?: boolean;
}

function matches(node: WorktreeNode, query: string): boolean {
  if (query === '') return true;
  const hay = `${node.name}\n${node.branch}\n${node.displayRoot}`.toLowerCase();
  return hay.includes(query);
}

/** Worktree badge: `linked` for a live view, the state label otherwise. */
function viewBadge(node: WorktreeNode): {tone: Tone; label: string} | null {
  const info = CHECKOUT_STATE[node.viewState];
  if (node.kind === 'main') return node.viewState === 'ready' ? null : {tone: info.tone, label: info.label};
  return {tone: info.tone, label: node.viewState === 'ready' ? 'linked' : `linked · ${info.label}`};
}

function TreeNode(props: {node: WorktreeNode; active: boolean; tab: TabId; toggle?: {open: boolean; onToggle: () => void}}) {
  const {node, active, tab, toggle} = props;
  const servable = isServable(node);
  // A checkout the server cannot prove (404/409) is not selectable; its state says why.
  const select = () => {
    if (servable) navigate({tab, target: node.targetId});
  };
  const view = viewBadge(node);
  const loss = pathLossDetails(node);
  const cleanup = indexCleanupDetails(node);
  const note = cleanup?.label ?? loss?.retention;
  return (
    <div
      class={`tree-item${node.kind === 'worktree' ? ' tree-wt' : ''}${active ? ' active' : ''}${servable ? '' : ' tree-disabled'}`}
      role="treeitem"
      aria-selected={active}
      aria-disabled={servable ? undefined : true}
      tabIndex={0}
      title={safeText(servable ? node.displayRoot : `${node.displayRoot}\n${unservableTitle(node)}`)}
      onClick={select}
      onKeyDown={event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          select();
        }
      }}
    >
      <div class="tree-item-main">
        {toggle !== undefined
          ? (
            <button
              type="button"
              class="tree-toggle"
              aria-label={toggle.open ? '접기' : '펼치기'}
              aria-expanded={toggle.open}
              onClick={event => {
                event.stopPropagation();
                toggle.onToggle();
              }}
            >
              {toggle.open ? '▾' : '▸'}
            </button>
          )
          : null}
        <Dot tone={dotTone(node)} />
        <div class="tree-item-text">
          <span class="tree-name">{safeText(node.name)}</span>
          <span class={`tree-branch${isDormant(node) ? '' : ' mono'}`}>{loss?.label ?? safeText(branchText(node))}</span>
          {note !== undefined ? <span class="tree-branch" title={cleanup?.title}>{note}</span> : null}
          {node.kind === 'worktree' && node.sharedIndex ? <span class="tree-branch">main과 색인 공유</span> : null}
          {loss?.recheckAt ? (
            <time class="tree-branch" dateTime={loss.recheckAt} title={formatClock(loss.recheckAt)}>
              재확인 기준 시각 {formatClock(loss.recheckAt)}
            </time>
          ) : null}
          {cleanup?.at ? (
            <time class="tree-branch" dateTime={cleanup.at} title={formatClock(cleanup.at)}>
              {cleanup.timeLabel} {formatClock(cleanup.at)}
            </time>
          ) : null}
        </div>
      </div>
      {loss === null && view !== null ? <Badge tone={view.tone} title={stateTitle(node)}>{view.label}</Badge> : null}
    </div>
  );
}

function ProjectGroupItem(props: {
  group: ProjectGroup;
  worktrees: readonly WorktreeNode[];
  open: boolean;
  selected: TargetId | null;
  tab: TabId;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  menuOpen: boolean;
  feedback: ProjectMenuFeedback | undefined;
  onToggle: () => void;
  onMenuOpenChange: (nextOpen: boolean) => void;
  onFeedback: (feedback: ProjectMenuFeedback | null) => void;
  onSynced: () => void;
  onRestored: () => void;
}) {
  const {group, worktrees, open, feedback} = props;
  const feedbackClass = feedback?.kind === 'error' ? 'inline-error' : 'action-feedback';
  const feedbackRole = feedback?.kind === 'error' ? 'alert' : 'status';
  return (
    <div role="group">
      <div class="tree-main-row">
        <TreeNode
          node={group.main}
          active={props.selected === group.main.targetId}
          tab={props.tab}
          {...(worktrees.length > 0 ? {toggle: {open, onToggle: props.onToggle}} : {})}
        />
        {group.main.viewState === 'ready' ? (
          <ProjectMenuControl
            node={group.main}
            readOnly={props.readOnly}
            readOnlyReason={props.readOnlyReason}
            menuOpen={props.menuOpen}
            onMenuOpenChange={props.onMenuOpenChange}
            onFeedback={props.onFeedback}
            onSynced={props.onSynced}
            onRestored={props.onRestored}
          />
        ) : null}
      </div>
      {feedback ? (
        <div class={`tree-menu-feedback ${feedbackClass}`} role={feedbackRole}>
          {safeText(feedback.text)}
        </div>
      ) : null}
      {open && worktrees.length > 0 ? (
        <div class="tree-children">
          {worktrees.map(node => (
            <TreeNode key={node.targetId} node={node} active={props.selected === node.targetId} tab={props.tab} />
          ))}
        </div>
      ) : null}
    </div>
  );
}

export function SidebarTree({projects, tab, selected, loading = false, readOnly, readOnlyReason, onSynced, onRestored}: Props) {
  const [query, setQuery] = useState('');
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(new Set());
  const [openMenuId, setOpenMenuId] = useState<string | null>(null);
  const [feedbackById, setFeedbackById] = useState<Record<string, ProjectMenuFeedback>>({});
  const [showDormant, setShowDormant] = useShowDormant();
  const needle = query.trim().toLowerCase();
  const nodes = useMemo(() => allNodes(projects), [projects]);
  const shownByDefault = useMemo(() => new Set(shownNodes(projects, nodes, false, selected)), [projects, nodes, selected]);
  const hidden = nodes.length - shownByDefault.size;

  const visible = useMemo(() => projects.flatMap(group => {
    // Only active checkouts show by default (plus the selected one); a dormant main
    // stays as the header of a group that still has a shown worktree.
    const shown = shownNodes(projects, [group.main, ...group.worktrees], showDormant, selected);
    if (!shown.includes(group.main)) return [];
    const live = group.worktrees.filter(node => shown.includes(node));
    if (needle === '') return [{group, worktrees: live}];
    const mainHit = matches(group.main, needle);
    const worktrees = mainHit ? live : live.filter(node => matches(node, needle));
    return mainHit || worktrees.length > 0 ? [{group, worktrees}] : [];
  }), [projects, needle, showDormant, selected]);
  // Hidden rows the search would match: offered instead of a bare "no results".
  const hiddenMatches = showDormant || needle === '' ? 0
    : nodes.filter(node => !shownByDefault.has(node) && matches(node, needle)).length;

  const toggle = (installId: string) => {
    const next = new Set(collapsed);
    if (next.has(installId)) next.delete(installId);
    else next.add(installId);
    setCollapsed(next);
  };

  const setProjectFeedback = (installId: string, feedback: ProjectMenuFeedback | null) => {
    setFeedbackById(prev => {
      const next = {...prev};
      if (feedback === null) delete next[installId];
      else next[installId] = feedback;
      return next;
    });
  };

  return (
    <aside class="sidebar" aria-label="프로젝트·워크트리">
      <div class="sidebar-search">
        <input
          type="search"
          placeholder="프로젝트 / 워크트리 / 브랜치 검색"
          aria-label="프로젝트, 워크트리, 브랜치 검색"
          value={query}
          onInput={event => setQuery(event.currentTarget.value)}
        />
      </div>
      <div class="sidebar-scroll" role="tree">
        <div
          class={`tree-item${selected === null ? ' active' : ''}`}
          role="treeitem"
          aria-selected={selected === null}
          tabIndex={0}
          onClick={() => navigate({tab, target: null})}
          onKeyDown={event => {
            if (event.key === 'Enter' || event.key === ' ') {
              event.preventDefault();
              navigate({tab, target: null});
            }
          }}
        >
          <div class="tree-item-main">
            <Dot tone="blue" />
            <div class="tree-item-text">
              <span class="tree-name">All Projects</span>
              <span class="tree-branch">전체 현황</span>
            </div>
          </div>
        </div>
        <div class="nav-section-label">
          <span>온보딩 프로젝트</span>
          <span class="mono">{loading ? '…' : projects.filter(group => shownNodes(projects, [group.main, ...group.worktrees], false, selected).length > 0).length}</span>
        </div>
        {loading
          ? <div class="sidebar-empty" role="status">프로젝트 목록을 불러오는 중…</div>
          : visible.length === 0
          ? <div class="sidebar-empty">{needle === '' ? '온보딩된 프로젝트가 없습니다.' : '검색 결과가 없습니다.'}</div>
          : visible.map(({group, worktrees}) => (
            <ProjectGroupItem
              key={group.installId}
              group={group}
              worktrees={worktrees}
              open={needle !== '' || !collapsed.has(group.installId)}
              selected={selected}
              tab={tab}
              readOnly={readOnly}
              readOnlyReason={readOnlyReason}
              menuOpen={openMenuId === group.installId}
              feedback={feedbackById[group.installId]}
              onToggle={() => toggle(group.installId)}
              onMenuOpenChange={nextOpen => setOpenMenuId(prev => (nextOpen ? group.installId : prev === group.installId ? null : prev))}
              onFeedback={feedback => setProjectFeedback(group.installId, feedback)}
              onSynced={onSynced}
              onRestored={onRestored}
            />
          ))}
        {!loading && hiddenMatches > 0
          ? (
            <button type="button" class="btn btn-sm sidebar-dormant" onClick={() => setShowDormant(true)}>
              숨긴 체크아웃에서 {hiddenMatches}개 일치, 펼치기
            </button>
          )
          : null}
        {!loading && hidden > 0
          ? (
            <button
              type="button"
              class="btn btn-sm sidebar-dormant"
              aria-pressed={showDormant}
              title={DORMANT_TOGGLE_TITLE}
              onClick={() => setShowDormant(!showDormant)}
            >
              {dormantToggleLabel(hidden, showDormant)}
            </button>
          )
          : null}
      </div>
    </aside>
  );
}
