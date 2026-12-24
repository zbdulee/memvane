// Wiki tab: the card list on the left, the open card with its source on the right
// (docs/design-local-web-ui.md §4.3.3). API calls arrive as props (`loadList`, `loadCard`,
// `loadSource`) so the page carries no client binding of its own. The open card lives in
// the URL hash (`#wiki?target=…&card=…`), which is also the shape of in-card links.

import type {ComponentChildren} from 'preact';
import {useEffect, useMemo, useRef, useState} from 'preact/hooks';
import type {
  SourceSpan,
  TargetId,
  WikiCardActionApplyResponse,
  WikiCardActionPreview,
  WikiCardDetail,
  WikiCardMeta,
  WikiListFilter,
  WikiListResponse,
  WikiSourceResponse,
  WorktreeNode,
} from '../api/types';
import {Badge} from '../components/Badge';
import {readOnlyHint} from '../components/ProjectActionsBar';
import {SafeMarkdown, cardHash} from '../components/SafeMarkdown';
import {
  type DiscardedRecompileHandlers,
  type LegacyReverifyHandlers,
  OutcomeRows,
  WikiVerifyBadge,
  WikiVerifyStatusPanel,
  outcomeFields,
} from '../components/WikiCardActions';
import {WikiProcessing} from '../components/WikiProcessing';
import {
  LIST_LIMIT,
  OVER_BUDGET_HINT,
  StaleBadge,
  type WikiListView,
  type WikiProjectProps,
  WikiSidebar,
  statusTone,
} from '../components/WikiSidebar';
import {relatedHref} from '../relatedLink';
import {routeHash} from '../router';
import {formatClock, formatCount, formatRelative, safeText} from '../text';

export interface WikiListQuery {
  status: WikiListFilter;
  q: string;
  limit: number;
}

export type LineRange = {startLine: number; endLine: number};

export interface WikiLoaders {
  loadList: (targetId: TargetId, query: WikiListQuery) => Promise<WikiListResponse>;
  loadCard: (targetId: TargetId, rel: string) => Promise<WikiCardDetail>;
  loadSource: (targetId: TargetId, rel: string, highlights: readonly LineRange[]) => Promise<WikiSourceResponse>;
}

export interface WikiPageProps extends WikiLoaders, WikiProjectProps {
  selected: WorktreeNode | null;
  overviewLoading: boolean;
  /** The shell's notices, shown above the detail pane. */
  children?: ComponentChildren;
  refreshToken?: number;
  previewRecompile?: (targetId: TargetId, rel: string) => Promise<WikiCardActionPreview>;
  applyRecompile?: (targetId: TargetId, rel: string, previewSha256: string) => Promise<WikiCardActionApplyResponse>;
  onRecompiled?: () => void;
  reverify?: {
    preview: (targetId: TargetId, rel: string) => Promise<WikiCardActionPreview>;
    apply: (targetId: TargetId, rel: string, sha: string) => Promise<WikiCardActionApplyResponse>;
    onQueued: () => void;
  };
}

type Load<T> = {state: 'idle'} | {state: 'loading'} | {state: 'loaded'; data: T} | {state: 'failed'; message: string};

const SEARCH_DELAY_MS = 300;
/** The width where the list folds away while a card is open (styles.css). */
const NARROW_LAYOUT = '(max-width: 760px)';

function failure(error: unknown): string {
  if (error instanceof Error) {
    const code = (error as Error & {code?: unknown}).code;
    return typeof code === 'string' && code !== '' ? `${code}: ${error.message}` : error.message;
  }
  return '불러오지 못했습니다.';
}

/** The `card` hash parameter of the current URL when it belongs to `targetId`. */
function cardFromHash(targetId: TargetId | null): string | null {
  const raw = window.location.hash;
  const question = raw.indexOf('?');
  if (targetId === null || question === -1 || !raw.startsWith('#wiki')) return null;
  const params = new URLSearchParams(raw.slice(question + 1));
  return params.get('target') === targetId ? params.get('card') : null;
}

function useCardParam(targetId: TargetId | null): string | null {
  const [card, setCard] = useState<string | null>(() => cardFromHash(targetId));
  useEffect(() => {
    const update = () => setCard(cardFromHash(targetId));
    update();
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, [targetId]);
  return card;
}

// ---------------------------------------------------------------- detail

function sourcePaths(detail: WikiCardDetail): string[] {
  const paths = new Set<string>(Object.keys(detail.frontmatter.sourceRevisions));
  for (const span of detail.frontmatter.sourceSpans) paths.add(span.path);
  return [...paths].sort();
}

function spansOf(spans: readonly SourceSpan[], path: string): LineRange[] {
  return spans.filter(span => span.path === path).map(span => ({startLine: span.startLine, endLine: span.endLine}));
}

function RelatedCards({detail, targetId}: {detail: WikiCardDetail; targetId: TargetId}) {
  const {related} = detail.frontmatter;
  if (related.length === 0) return null;
  return (
    <section class="wiki-block" aria-label="related">
      <h3 class="sub-title">related</h3>
      <ul class="wiki-related">
        {related.map(item => {
          const href = relatedHref(item, rel => cardHash(targetId, rel));
          return (
            <li key={item.name}>
              {href === null
                ? <span class="muted">{safeText(item.name)}</span>
                : <a href={href} title={safeText(item.rel)}>{safeText(item.name)}</a>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Frontmatter({detail}: {detail: WikiCardDetail}) {
  const front = detail.frontmatter;
  const revisions = Object.entries(front.sourceRevisions);
  return (
    <div class="table-wrap wiki-frontmatter">
      <table aria-label="카드 기록">
        <tbody>
          <tr><th>createdBy</th><td class="mono">{front.createdBy === null ? '—' : safeText(front.createdBy)}</td></tr>
          <tr>
            <th>sourceRevisions</th>
            <td class="mono">
              {revisions.length === 0 ? '—' : revisions.map(([path, sha]) => (
                <div key={path}>{safeText(path)} <span class="muted">{safeText(sha.slice(0, 12))}</span></div>
              ))}
            </td>
          </tr>
          <tr>
            <th>sourceSpans</th>
            <td class="mono">
              {front.sourceSpans.length === 0 ? '—' : front.sourceSpans.map((span, index) => (
                <div key={index}>{safeText(span.path)}:{span.startLine}-{span.endLine}</div>
              ))}
            </td>
          </tr>
          <tr><th>aliases</th><td>{front.aliases.length === 0 ? '—' : front.aliases.map(safeText).join(', ')}</td></tr>
        </tbody>
      </table>
    </div>
  );
}

/** The card's name: from the loaded list, else its first heading, else its file name. */
function cardTitle(rel: string, meta: WikiCardMeta | undefined, detail: WikiCardDetail | null): string {
  if (meta !== undefined) return meta.title;
  const heading = detail?.blocks.map(block => /^# (.+)$/m.exec(block.markdown)?.[1]).find(Boolean);
  return heading ?? rel.split('/').pop()?.replace(/\.md$/, '') ?? rel;
}

function CardFacts({detail, meta}: {detail: WikiCardDetail; meta: WikiCardMeta | undefined}) {
  const {status} = detail.frontmatter;
  return (
    <div class="wiki-facts">
      <Badge tone={statusTone(status)}>{status}</Badge>
      <StaleBadge reason={detail.staleReason} />
      <WikiVerifyBadge status={status} fields={outcomeFields(detail.verifyOutcome)} />
      {meta === undefined ? null : (
        <>
          <span>토큰(추정) {formatCount(meta.tokens)}</span>
          <span title={formatClock(meta.updatedAt)}>수정 {formatRelative(meta.updatedAt)}</span>
        </>
      )}
    </div>
  );
}

/** The body without a first heading that only repeats the title above it. */
function bodyOf(markdown: string, title: string): string {
  const first = /^\s*# (.+)\n?/.exec(markdown);
  return first?.[1]?.trim() === title ? markdown.slice(first[0].length) : markdown;
}

function CardBody({detail, title, resolveCard}: {
  detail: WikiCardDetail;
  title: string;
  resolveCard: (name: string) => string | null;
}) {
  if (detail.blocks.length === 0) return <div class="empty-note">본문이 비어 있습니다.</div>;
  return (
    <>
      {detail.blocks.map((block, index) => (
        <section key={index} class="wiki-block" aria-label={block.kind === 'auto' ? 'auto 블록' : '수동 블록'}>
          <div class="wiki-block-label muted">{block.kind === 'auto' ? 'auto 블록 · 자동 생성' : '수동 보존 블록'}</div>
          <SafeMarkdown markdown={index === 0 ? bodyOf(block.markdown, title) : block.markdown} targetId={detail.targetId} cardRel={detail.rel} resolveCard={resolveCard} />
        </section>
      ))}
    </>
  );
}

function SourceLines({data}: {data: WikiSourceResponse}) {
  const box = useRef<HTMLDivElement | null>(null);
  const first = data.highlights[0]?.startLine ?? null;
  // Scroll the source box alone: the card beside it stays where the reader left it.
  useEffect(() => {
    const hit = box.current?.querySelector('.src-line-hl');
    if (!box.current || !hit) return;
    box.current.scrollTop += hit.getBoundingClientRect().top - box.current.getBoundingClientRect().top - 40;
  }, [data.rel, first]);
  const marked = (line: number) => data.highlights.some(span => line >= span.startLine && line <= span.endLine);
  return (
    <>
      <div class="card-sub mono">{safeText(data.rel)} · {formatCount(data.lines.length)}줄{data.truncated ? ' · 256 KiB에서 잘림' : ''}</div>
      <div class="code-block wiki-source-lines" ref={box} tabIndex={0} role="region" aria-label="원문 내용">
        {data.lines.map((text, index) => {
          const line = index + 1;
          const hit = marked(line);
          return (
            <div key={line} class={`src-line${hit ? ' src-line-hl' : ''}`}>
              <span class="src-no muted">{line}</span>
              <span class="src-text">{hit ? <mark>{safeText(text)}</mark> : safeText(text)}</span>
            </div>
          );
        })}
      </div>
    </>
  );
}

function SourceView({source, onClose}: {source: Load<WikiSourceResponse>; onClose: () => void}) {
  if (source.state === 'idle') return null;
  return (
    <section class="wiki-block wiki-source" aria-label="원문 나란히 보기">
      <div class="card-header">
        <h3 class="sub-title">원문</h3>
        <button type="button" class="link-btn" onClick={onClose}>닫기</button>
      </div>
      {source.state === 'loading' ? <div class="muted">불러오는 중…</div> : null}
      {source.state === 'failed' ? <div class="inline-error">{safeText(source.message)}</div> : null}
      {source.state === 'loaded' ? <SourceLines data={source.data} /> : null}
    </section>
  );
}

function SourceButtons({paths, open, onSource}: {
  paths: readonly string[];
  open: string | null;
  onSource: (path: string | null) => void;
}) {
  return (
    <div class="card-actions wiki-sources">
      {paths.map(path => (
        <button key={path} type="button" class={`filter-btn${open === path ? ' active' : ''}`} aria-pressed={open === path}
          onClick={() => onSource(open === path ? null : path)}>
          원문 보기 · <span class="mono">{safeText(path)}</span>
        </button>
      ))}
    </div>
  );
}

/** The first source opens with the card; `null` is a source the reader closed. */
function openSource(chosen: string | null | undefined, paths: readonly string[]): string | null {
  if (chosen === null) return null;
  return chosen !== undefined && paths.includes(chosen) ? chosen : paths[0] ?? null;
}

function CardDetail(props: {
  detail: WikiCardDetail;
  meta: WikiCardMeta | undefined;
  resolveCard: (name: string) => string | null;
  loadSource: WikiLoaders['loadSource'];
  discardedRecompile?: DiscardedRecompileHandlers | undefined;
  legacyReverify?: LegacyReverifyHandlers | undefined;
  lockReason: string | null;
}) {
  const {detail} = props;
  const paths = sourcePaths(detail);
  const buttons = useRef<HTMLDivElement | null>(null);
  const [chosen, setChosen] = useState<string | null | undefined>(undefined);
  const open = openSource(chosen, paths);
  const spans = open === null ? [] : spansOf(detail.frontmatter.sourceSpans, open);
  const source = useReloadableLoad(
    open === null ? null : JSON.stringify([open, detail.frontmatter.sourceRevisions[open], spans]),
    0,
    () => props.loadSource(detail.targetId, open as string, spans),
  );
  return (
    <div class="wiki-detail">
      <CardFacts detail={detail} meta={props.meta} />
      {props.meta?.overBudget ? <p class="card-sub">{OVER_BUDGET_HINT}</p> : null}
      <WikiVerifyStatusPanel
        detail={detail}
        discardedRecompile={props.discardedRecompile}
        legacyReverify={props.legacyReverify}
        lockReason={props.lockReason}
      />
      {paths.length > 0 ? <div ref={buttons}><SourceButtons paths={paths} open={open} onSource={setChosen} /></div> : null}
      <div class={`wiki-split${open !== null ? ' wiki-split-open' : ''}`}>
        <div><CardBody detail={detail} title={cardTitle(detail.rel, props.meta, detail)} resolveCard={props.resolveCard} /></div>
        <SourceView source={source} onClose={() => {
          buttons.current?.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus();
          setChosen(null);
        }} />
      </div>
      <RelatedCards detail={detail} targetId={detail.targetId} />
      <section class="wiki-block wiki-records">
        <Frontmatter detail={detail} />
        <OutcomeRows outcome={detail.verifyOutcome} />
      </section>
    </div>
  );
}

// ---------------------------------------------------------------- page

/** Loads once per `key` and again on `reloadTick`, keeping the shown data while it reloads. */
function useReloadableLoad<T>(
  key: string | null,
  reloadTick: number,
  fetcher: () => Promise<T>,
): Load<T> {
  const [entry, setEntry] = useState<{key: string | null; load: Load<T>}>({key: null, load: {state: 'idle'}});
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  useEffect(() => {
    if (key === null) return;
    let live = true;
    fetcherRef.current().then(
      data => {
        if (live) setEntry({key, load: {state: 'loaded', data}});
      },
      error => {
        if (live) setEntry({key, load: {state: 'failed', message: failure(error)}});
      },
    );
    return () => {
      live = false;
    };
  }, [key, reloadTick]);
  if (key === null) return {state: 'idle'};
  return entry.key === key ? entry.load : {state: 'loading'};
}

function listKeyOf(targetId: TargetId | null, filter: WikiListFilter, q: string): string | null {
  return targetId === null ? null : `${targetId}\0${filter}\0${q}`;
}

function cardKeyOf(targetId: TargetId | null, activeCard: string | null): string | null {
  return targetId === null || activeCard === null ? null : `${targetId}\0${activeCard}`;
}

function CardPane(props: {
  activeCard: string;
  targetId: TargetId;
  fromRecall: boolean;
  detail: Load<WikiCardDetail>;
  meta: WikiCardMeta | undefined;
  titleRef: {current: HTMLHeadingElement | null};
  resolveCard: (name: string) => string | null;
  loadSource: WikiLoaders['loadSource'];
  discardedRecompile?: DiscardedRecompileHandlers | undefined;
  legacyReverify?: LegacyReverifyHandlers | undefined;
  lockReason: string | null;
}) {
  const {activeCard, detail, targetId} = props;
  const processing = routeHash({tab: 'wiki', target: targetId});
  const data = detail.state === 'loaded' ? detail.data : null;
  return (
    <section class="card" aria-label="카드 상세">
      <a class="btn wiki-back" href={processing}>목록</a>
      <div class="card-header">
        <div>
          <h2 class="card-title wiki-title" tabIndex={-1} ref={props.titleRef}>{safeText(cardTitle(activeCard, props.meta, data))}</h2>
          <div class="cell-sub mono">{safeText(activeCard)}</div>
        </div>
        {props.fromRecall
          ? <div class="card-actions"><a class="btn" href={routeHash({tab: 'recall', target: targetId})}>← Recall로 돌아가기</a></div>
          : null}
      </div>
      {detail.state === 'loading' ? <div class="muted">불러오는 중…</div> : null}
      {detail.state === 'failed' ? (
        <>
          <div class="inline-error" role="alert">{safeText(detail.message)}</div>
          <a href={processing}>처리 현황</a>
        </>
      ) : null}
      {data === null ? null : (
        <CardDetail
          key={`${targetId}:${data.rel}`}
          detail={data}
          meta={props.meta}
          resolveCard={props.resolveCard}
          loadSource={props.loadSource}
          discardedRecompile={props.discardedRecompile}
          legacyReverify={props.legacyReverify}
          lockReason={props.lockReason}
        />
      )}
    </section>
  );
}

function buildDiscardedRecompile(
  targetId: TargetId | null,
  worktree: boolean,
  readOnly: boolean,
  detail: Load<WikiCardDetail>,
  previewRecompile?: (targetId: TargetId, rel: string) => Promise<WikiCardActionPreview>,
  applyRecompile?: (targetId: TargetId, rel: string, previewSha256: string) => Promise<WikiCardActionApplyResponse>,
  onRecompiled?: () => void,
): DiscardedRecompileHandlers | undefined {
  if (targetId === null || previewRecompile === undefined || applyRecompile === undefined || detail.state !== 'loaded') {
    return undefined;
  }
  const rel = detail.data.rel;
  return {
    canRecompile: !worktree && !readOnly,
    previewRecompile: () => previewRecompile(targetId, rel),
    applyRecompile: sha => applyRecompile(targetId, rel, sha),
    onQueued: onRecompiled,
  };
}

function buildLegacyReverify(
  targetId: TargetId,
  worktree: boolean,
  readOnly: boolean,
  detail: Load<WikiCardDetail>,
  reverify: WikiPageProps['reverify'],
): LegacyReverifyHandlers | undefined {
  const rel = detail.state === 'loaded' && detail.data.legacyReverifyEligible ? detail.data.rel : null;
  if (worktree || readOnly || rel === null || !reverify) return undefined;
  return {
    preview: () => reverify.preview(targetId, rel),
    apply: sha => reverify.apply(targetId, rel, sha),
    onQueued: reverify.onQueued,
  };
}

function lockReasonOf(worktree: boolean, props: WikiProjectProps): string | null {
  if (worktree) return 'main checkout에서만 실행할 수 있습니다.';
  return props.readOnly ? readOnlyHint(props.readOnlyReason) ?? '읽기 전용입니다.' : null;
}

/** `[[name]]` links of a card body, matched against the loaded list. */
function cardResolver(cards: readonly WikiCardMeta[]): (name: string) => string | null {
  const rels = new Set(cards.map(card => card.rel));
  const byStem = new Map<string, string>();
  for (const {rel} of cards) {
    const stem = rel.split('/').pop()?.replace(/\.md$/, '') ?? '';
    byStem.set(stem, byStem.has(stem) ? '' : rel);
  }
  return name => (rels.has(name) ? name : byStem.get(name) || null);
}

/**
 * A card opens at its top. On a narrow screen the list and the card replace each other,
 * so the focus goes along: to the card's title, and back to the card that was open.
 */
function useCardFocus(activeCard: string | null) {
  const pageRef = useRef<HTMLDivElement | null>(null);
  const titleRef = useRef<HTMLHeadingElement | null>(null);
  const previous = useRef(activeCard);
  useEffect(() => {
    const before = previous.current;
    previous.current = activeCard;
    if (before === activeCard) return;
    if (pageRef.current !== null) pageRef.current.scrollTop = 0;
    if (!window.matchMedia(NARROW_LAYOUT).matches) return;
    if (activeCard !== null) titleRef.current?.focus();
    else [...document.querySelectorAll<HTMLElement>('.wiki-item[data-rel]')].find(item => item.dataset.rel === before)?.focus();
  }, [activeCard]);
  return {pageRef, titleRef};
}

function listView(list: Load<WikiListResponse>): WikiListView {
  if (list.state === 'loaded') {
    return {state: 'loaded', cards: list.data.cards, truncated: list.data.truncated, summary: list.data.generatedSummary};
  }
  return list.state === 'failed' ? list : {state: 'loading'};
}

const NO_CARDS: readonly WikiCardMeta[] = [];

export function WikiPage(props: WikiPageProps) {
  const {selected, refreshToken = 0, readOnly} = props;
  const targetId = selected?.targetId ?? null;
  const [filter, setFilter] = useState<WikiListFilter>('all');
  const [query, setQuery] = useState('');
  const [appliedQuery, setAppliedQuery] = useState('');
  const [skipDrafts, setSkipDrafts] = useState<Readonly<Record<TargetId, string | undefined>>>({});
  const activeCard = useCardParam(targetId);
  const {pageRef, titleRef} = useCardFocus(activeCard);

  useEffect(() => {
    const timer = window.setTimeout(() => setAppliedQuery(query.trim()), SEARCH_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  const list = useReloadableLoad(
    listKeyOf(targetId, filter, appliedQuery),
    refreshToken,
    () => props.loadList(targetId as TargetId, {status: filter, q: appliedQuery, limit: LIST_LIMIT}),
  );
  const detail = useReloadableLoad(
    cardKeyOf(targetId, activeCard),
    refreshToken,
    () => props.loadCard(targetId as TargetId, activeCard as string),
  );
  // The processing counts are the project's, whatever the filter: they stay while a new list loads.
  const answered = useRef<{targetId: TargetId; list: WikiListResponse} | null>(null);
  if (list.state === 'loaded' && targetId !== null) answered.current = {targetId, list: list.data};
  const cards = list.state === 'loaded' ? list.data.cards : NO_CARDS;
  const resolveCard = useMemo(() => cardResolver(cards), [cards]);
  const worktree = selected?.kind === 'worktree';
  return (
    <>
      <WikiSidebar
        {...props}
        active={activeCard}
        list={listView(list)}
        filter={filter}
        query={query}
        onFilter={setFilter}
        onQuery={setQuery}
      />
      <main class="main-wrap">
        <div class="main-scroll" ref={pageRef}>
          {props.children}
          {selected === null || targetId === null ? (
            <section class="card" aria-label="Wiki 카드 브라우저">
              <h2 class="card-title">Wiki 카드 브라우저</h2>
              <div class="empty-note">
                {props.overviewLoading
                  ? '불러오는 중…'
                  : '왼쪽에서 프로젝트나 worktree를 선택하면 그 체크아웃의 위키 카드를 보여 줍니다.'}
              </div>
            </section>
          ) : activeCard === null ? (
            <WikiProcessing
              targetId={targetId}
              name={safeText(selected.name)}
              worktree={worktree}
              readOnly={readOnly}
              refreshToken={refreshToken}
              list={answered.current?.targetId === targetId ? answered.current.list : null}
              onApplied={props.onRecompiled}
              skipPathsDraft={skipDrafts[targetId]}
              onSkipPathsDraft={lines => setSkipDrafts(all => ({...all, [targetId]: lines}))}
            />
          ) : (
            <CardPane
              activeCard={activeCard}
              targetId={targetId}
              fromRecall={new URLSearchParams(window.location.hash.split('?', 2)[1]).get('from') === 'recall'}
              detail={detail}
              meta={cards.find(card => card.rel === activeCard)}
              titleRef={titleRef}
              resolveCard={resolveCard}
              loadSource={props.loadSource}
              discardedRecompile={buildDiscardedRecompile(
                targetId, worktree, readOnly, detail, props.previewRecompile, props.applyRecompile, props.onRecompiled,
              )}
              legacyReverify={buildLegacyReverify(targetId, worktree, readOnly, detail, props.reverify)}
              lockReason={lockReasonOf(worktree, props)}
            />
          )}
        </div>
      </main>
    </>
  );
}
