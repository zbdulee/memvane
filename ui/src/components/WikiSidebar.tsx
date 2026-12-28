// The Wiki tab's left column: which checkout, which cards, and the cards themselves.

import {useEffect, useRef, useState} from 'preact/hooks';
import type {
  ProjectGroup,
  ReadOnlyReason,
  TargetId,
  WikiCardMeta,
  WikiCardStatus,
  WikiGeneratedSummary,
  WikiListFilter,
  WikiStaleReason,
  WorktreeNode,
} from '../api/types';
import {CHECKOUT_STATE, branchText, checkoutKind, isServable, shownNodes} from '../checkoutState';
import {useShowDormant} from '../dormantPref';
import {navigate, routeHash} from '../router';
import {allNodes, findGroup} from '../scope';
import {formatClock, formatCount, formatRelative, safeText} from '../text';
import {Badge, type Tone} from './Badge';
import {ProjectMenuControl, type ProjectMenuFeedback} from './ProjectMenuControl';
import {cardHash} from './SafeMarkdown';
import {WikiVerifyBadge, generatedChips} from './WikiCardActions';

export const LIST_LIMIT = 200;

export const OVER_BUDGET_HINT =
  '700토큰은 Selector에 맞춘 카드 본문의 목표 길이입니다. 이를 넘으면 Selector가 본문 앞부분만 보고 채점할 수 있습니다. '
  + '카드를 만들거나 갱신할 때 본문이 길면 나누도록 한 차례 요청합니다. 긴 채로 남아 있는 카드를 나중에 자동으로 나누지는 않습니다.';

const FILTERS: readonly {id: WikiListFilter; label: string; title?: string}[] = [
  {id: 'all', label: '전체'},
  {id: 'verified', label: 'verified'},
  {id: 'generated', label: 'generated'},
  {id: 'pending', label: '검수·교체 대기'},
  {
    id: 'stale',
    label: '원문 불일치',
    title: '원문 삭제: 카드가 인용한 원문 파일이 사라짐 · 원문 변경: 원문 내용이 카드가 기록한 해시와 다름',
  },
  {id: 'hidden', label: 'skipPaths 숨김'},
  {id: 'over_budget', label: '700토큰 초과', title: OVER_BUDGET_HINT},
  {
    id: 'discarded',
    label: '휴지통',
    title: '검수에서 연속으로 부정 판정을 받아 휴지통으로 옮긴 카드입니다. 원문을 편집하거나 재컴파일하면 되살릴 수 있습니다.',
  },
];

export function statusTone(status: WikiCardStatus): Tone {
  return status === 'discarded' ? 'red' : 'muted';
}

const STALE_BADGE: Record<WikiStaleReason, {tone: 'red' | 'amber'; label: string; title: string}> = {
  source_deleted: {tone: 'red', label: '원문 삭제', title: '카드가 인용한 원문 파일이 이 체크아웃에 없습니다.'},
  source_changed: {tone: 'amber', label: '원문 변경', title: '원문 내용이 카드가 기록한 해시와 다릅니다.'},
};

export function StaleBadge({reason}: {reason: WikiStaleReason | null}) {
  if (reason === null) return null;
  const badge = STALE_BADGE[reason];
  return <Badge tone={badge.tone} title={badge.title}>{badge.label}</Badge>;
}

function CardItem({card, href, active, tabStop, onFocus}: {
  card: WikiCardMeta;
  href: string | null;
  active: boolean;
  tabStop: boolean;
  onFocus: () => void;
}) {
  return (
    <li>
      <a
        class={`wiki-item${active ? ' active' : ''}`}
        {...(href === null ? {} : {href})}
        data-rel={card.rel}
        tabIndex={tabStop ? 0 : -1}
        {...(active ? {'aria-current': 'page' as const} : {})}
        onFocus={onFocus}
      >
        <strong class="wiki-item-line">{safeText(card.title)}</strong>
        <span class="wiki-item-line wiki-item-path mono" title={safeText(card.rel)}>{safeText(card.rel)}</span>
        <span class="wiki-item-state">
          <Badge tone={statusTone(card.status)}>{card.status}</Badge>
          <StaleBadge reason={card.staleReason} />
          <WikiVerifyBadge
            status={card.status}
            fields={{
              verdict: card.verifyVerdict,
              result: card.verifyResult,
              jobState: card.verifyJobState,
              jobReason: card.verifyJobReason ?? null,
            }}
          />
          {card.hidden ? <Badge tone="muted">skipPaths 숨김</Badge> : null}
          {card.overBudget ? <Badge tone="muted">700토큰 초과</Badge> : null}
          <span class="wiki-item-end" title={`토큰(추정) · 수정 ${formatClock(card.updatedAt)}`}>
            {formatCount(card.tokens)} · {formatRelative(card.updatedAt)}
          </span>
        </span>
      </a>
    </li>
  );
}

const STEP: Readonly<Record<string, (at: number, last: number) => number>> = {
  ArrowDown: (at, last) => Math.min(at + 1, last),
  ArrowUp: at => Math.max(at - 1, 0),
  Home: () => 0,
  End: (_at, last) => last,
};

/** One tab stop: the arrows, Home and End move between the cards and Enter opens one. */
function CardList({cards, active, hrefOf}: {
  cards: readonly WikiCardMeta[];
  active: string | null;
  hrefOf: (rel: string) => string | null;
}) {
  const [focused, setFocused] = useState<string | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);
  const has = (rel: string | null) => rel !== null && cards.some(card => card.rel === rel);
  const stop = has(focused) ? focused : has(active) ? active : cards[0]?.rel ?? null;

  useEffect(() => {
    setFocused(null);
    listRef.current?.querySelector('[aria-current]')?.scrollIntoView({block: 'nearest'});
  }, [active]);

  if (cards.length === 0) return <div class="sidebar-empty">조건에 맞는 카드가 없습니다.</div>;
  return (
    <ul
      ref={listRef}
      class="wiki-items"
      aria-label="Wiki 카드 목록"
      onKeyDown={event => {
        const step = STEP[event.key];
        if (step === undefined) return;
        const items = [...event.currentTarget.querySelectorAll<HTMLAnchorElement>('.wiki-item')];
        const at = items.indexOf(document.activeElement as HTMLAnchorElement);
        if (at === -1) return;
        event.preventDefault();
        items[step(at, items.length - 1)]?.focus();
      }}
    >
      {cards.map(card => (
        <CardItem key={card.rel} card={card} href={hrefOf(card.rel)} active={card.rel === active}
          tabStop={card.rel === stop} onFocus={() => setFocused(card.rel)} />
      ))}
    </ul>
  );
}

export interface WikiProjectProps {
  projects: readonly ProjectGroup[];
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  onSynced: () => void;
  onRestored: () => void;
}

function CheckoutOption({node}: {node: WorktreeNode}) {
  const servable = isServable(node);
  return (
    <option value={node.targetId} disabled={!servable}>
      {node.kind === 'worktree' ? '\u00a0\u00a0' : ''}{safeText(node.name)} · {safeText(branchText(node))}
      {servable ? '' : ` (${CHECKOUT_STATE[node.viewState].label})`}
    </option>
  );
}

function MenuFeedback({feedback}: {feedback: ProjectMenuFeedback | null}) {
  if (feedback === null) return null;
  const failed = feedback.kind === 'error';
  return (
    <div class={failed ? 'inline-error' : 'action-feedback'} role={failed ? 'alert' : 'status'}>
      {safeText(feedback.text)}
    </div>
  );
}

/** The project menu acts on the main checkout, whichever checkout of the project is open. */
function mainOf(projects: readonly ProjectGroup[], selected: WorktreeNode | null): WorktreeNode | null {
  return selected === null ? null : findGroup(projects, selected.installId)?.main ?? null;
}

function ProjectPicker({selected, projects, readOnly, readOnlyReason, onSynced, onRestored}:
  WikiProjectProps & {selected: WorktreeNode | null}) {
  const [showDormant] = useShowDormant();
  const [menuOpen, setMenuOpen] = useState(false);
  const [feedback, setFeedback] = useState<ProjectMenuFeedback | null>(null);
  const nodes = shownNodes(projects, allNodes(projects), showDormant, selected?.targetId ?? null);
  const main = mainOf(projects, selected);
  useEffect(() => {
    setMenuOpen(false);
    setFeedback(null);
  }, [main?.targetId]);
  return (
    <>
      <div class="wiki-project">
        <select
          aria-label="프로젝트·worktree"
          value={selected?.targetId ?? ''}
          onChange={event => navigate({tab: 'wiki', target: event.currentTarget.value || null})}
        >
          <option value="">All Projects</option>
          {nodes.map(node => <CheckoutOption key={node.targetId} node={node} />)}
        </select>
        {main?.viewState === 'ready' ? (
          <ProjectMenuControl node={main} readOnly={readOnly} readOnlyReason={readOnlyReason} menuOpen={menuOpen}
            onMenuOpenChange={setMenuOpen} onFeedback={setFeedback} onSynced={onSynced} onRestored={onRestored} />
        ) : null}
      </div>
      {selected === null ? null : <div class="card-sub"><Badge tone="muted">{checkoutKind(selected)}</Badge></div>}
      <MenuFeedback feedback={feedback} />
    </>
  );
}

function ProcessingLink({target, current, summary}: {
  target: WorktreeNode;
  current: boolean;
  summary: WikiGeneratedSummary | undefined;
}) {
  const marks = summary === undefined ? [] : generatedChips(summary).filter(chip => chip.tone !== 'muted');
  return (
    <a class={`wiki-item wiki-processing-link${current ? ' active' : ''}`} href={routeHash({tab: 'wiki', target: target.targetId})}
      {...(current ? {'aria-current': 'page' as const} : {})}>
      <span>처리 현황</span>
      {marks.map(chip => <Badge key={chip.key} tone={chip.tone}>{chip.label} {formatCount(chip.count)}</Badge>)}
    </a>
  );
}

export type WikiListView =
  | {state: 'loading'}
  | {state: 'failed'; message: string}
  | {state: 'loaded'; cards: readonly WikiCardMeta[]; truncated: boolean; summary: WikiGeneratedSummary | undefined};

function ListBody({list, active, targetId}: {list: WikiListView; active: string | null; targetId: TargetId}) {
  if (list.state === 'loading') return <div class="sidebar-empty" role="status">불러오는 중…</div>;
  if (list.state === 'failed') {
    return <div class="sidebar-empty"><span class="inline-error" role="alert">{safeText(list.message)}</span></div>;
  }
  return (
    <>
      <CardList cards={list.cards} active={active} hrefOf={rel => cardHash(targetId, rel)} />
      {list.truncated
        ? <div class="sidebar-empty">목록이 {formatCount(LIST_LIMIT)}개에서 잘렸습니다. 필터나 검색으로 좁혀 보세요.</div>
        : null}
    </>
  );
}

export function WikiSidebar(props: WikiProjectProps & {
  selected: WorktreeNode | null;
  active: string | null;
  list: WikiListView;
  filter: WikiListFilter;
  query: string;
  onFilter: (filter: WikiListFilter) => void;
  onQuery: (query: string) => void;
}) {
  const {selected, active, list, filter} = props;
  const hint = FILTERS.find(item => item.id === filter)?.title;
  return (
    <aside class={`sidebar wiki-side${active === null ? '' : ' wiki-side-folded'}`} aria-label="Wiki 카드 목록">
      <div class="sidebar-search">
        <ProjectPicker {...props} />
        {selected === null ? null : (
          <>
            <div class="wiki-toolbar">
              <select aria-label="카드 필터" value={filter} onChange={event => props.onFilter(event.currentTarget.value as WikiListFilter)}>
                {FILTERS.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
              </select>
              <input
                type="search"
                placeholder="제목·경로·본문 검색"
                aria-label="카드 검색"
                maxLength={256}
                value={props.query}
                onInput={event => props.onQuery(event.currentTarget.value)}
              />
            </div>
            {hint === undefined ? null : <p class="card-sub">{hint}</p>}
          </>
        )}
      </div>
      {selected === null ? null : (
        <>
          <ProcessingLink target={selected} current={active === null} summary={list.state === 'loaded' ? list.summary : undefined} />
          <div class="sidebar-scroll">
            <ListBody list={list} active={active} targetId={selected.targetId} />
          </div>
        </>
      )}
    </aside>
  );
}
