// Wiki card browser and side-by-side source viewer (docs/design-local-web-ui.md §4.3.3).
// API calls arrive as props (`loadList`, `loadCard`, `loadSource`) so the page
// carries no client binding of its own. The open card lives in the URL hash
// (`#wiki?target=…&card=…`), which is also the shape of in-card links.

import {useEffect, useMemo, useRef, useState} from 'preact/hooks';
import type {
  SourceSpan,
  TargetId,
  WikiCardActionApplyResponse,
  WikiCardActionPreview,
  WikiCardDetail,
  WikiCardMeta,
  WikiCardStatus,
  WikiDedupStatus,
  WikiGeneratedSummary,
  WikiLedgerSummary,
  WikiListFilter,
  WikiPipelineStatus,
  WikiStaleReason,
  WikiListResponse,
  WikiPublicationUsage,
  WikiSourceResponse,
  WorktreeNode,
} from '../api/types';
import {Badge, type Tone} from '../components/Badge';
import {ProjectSkipPaths} from '../components/ProjectSkipPaths';
import {SafeMarkdown, cardHash} from '../components/SafeMarkdown';
import {
  type DiscardedRecompileHandlers,
  type LegacyReverifyHandlers,
  WikiGeneratedStatusBar,
  WikiV1MigrationBanner,
  WikiVerifyBadge,
  WikiVerifyStatusPanel,
} from '../components/WikiCardActions';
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

export interface WikiPageProps extends WikiLoaders {
  selected: WorktreeNode | null;
  refreshToken?: number;
  readOnly?: boolean;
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

const LIST_LIMIT = 200;
const SEARCH_DELAY_MS = 300;

const OVER_BUDGET_HINT =
  '700토큰은 Selector의 카드 본문 목표입니다. 예산을 넘으면 Selector는 본문 앞부분으로 채점할 수 있습니다. '
  + '카드 생성·갱신 때 분할을 한 차례 요청하며, 남아 있는 긴 카드는 자동으로 소급 분할하지 않습니다.';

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
    title: '연속 검수 부정으로 보류된 카드입니다. 원문 편집 또는 재컴파일로 회복할 수 있습니다.',
  },
];

function statusTone(status: WikiCardStatus): Tone {
  if (status === 'verified') return 'green';
  return status === 'discarded' ? 'red' : 'amber';
}

const STALE_BADGE: Record<WikiStaleReason, {tone: 'red' | 'amber'; label: string; title: string}> = {
  source_deleted: {tone: 'red', label: '원문 삭제', title: '카드가 인용한 원문 파일이 이 체크아웃에 없습니다.'},
  source_changed: {tone: 'amber', label: '원문 변경', title: '원문 내용이 카드가 기록한 해시와 다릅니다.'},
};

interface StatusItem {
  key: string;
  label: string;
  count: number;
  tone: Tone;
  hint: string;
  always?: boolean;
}

function toneForCount(count: number, nonzero: Tone): Tone {
  return count > 0 ? nonzero : 'muted';
}

function defaultPipeline(ledger: WikiLedgerSummary): WikiPipelineStatus {
  return {
    compileQueued: ledger.compileJobs, compileClaimed: 0, compileDeferred: 0, compileCapacityHeld: 0,
    verifyQueued: ledger.verifyJobs, verifyClaimed: 0, verifyDeferred: 0, verifyDone: 0, verifyDropped: 0,
    inboxPending: 0, retiredCount: 0,
  };
}

function defaultDedup(ledger: WikiLedgerSummary): WikiDedupStatus {
  return {queued: ledger.dedupPairs, claimed: 0, done: 0, merged: 0, keptSeparate: 0, cooling: false, coolingEngines: []};
}

function pipelineItems(ledger: WikiLedgerSummary, pipe: WikiPipelineStatus | undefined): StatusItem[] {
  const p = pipe ?? defaultPipeline(ledger);
  return [
    {key: 'compileQueued', label: 'Compile 대기', count: p.compileQueued, tone: toneForCount(p.compileQueued, 'blue'), hint: '원장에서 생성·갱신을 기다리는 compile 작업 수입니다.', always: true},
    {key: 'compileClaimed', label: 'Compile 처리 중', count: p.compileClaimed, tone: 'blue', hint: '백그라운드 worker가 현재 생성·갱신 중인 작업 수입니다.'},
    {key: 'compileDeferred', label: 'Compile 보류', count: p.compileDeferred, tone: 'amber', hint: '일시 오류·엔진 식힘 등으로 재시도 대기 중인 compile 작업 수입니다.'},
    {key: 'capacityHeld', label: '용량 보류', count: p.compileCapacityHeld, tone: 'amber', hint: '자원·비용 상한에 따라 다음 주기로 보류된 compile 작업 수입니다.'},
    {key: 'verifyQueued', label: '검수 대기', count: p.verifyQueued, tone: toneForCount(p.verifyQueued, 'blue'), hint: '원장 검수 대기열에 등록된 작업 수입니다.', always: true},
    {key: 'verifyClaimed', label: '검수 처리 중', count: p.verifyClaimed, tone: 'blue', hint: '백그라운드 worker가 현재 검수 중인 작업 수입니다.'},
    {key: 'verifyDeferred', label: '검수 보류', count: p.verifyDeferred, tone: 'amber', hint: '엔진 일시 불가·시간 초과 등으로 재시도 대기 중인 검수 작업 수입니다.'},
    {key: 'verifyDropped', label: '검수 중단', count: p.verifyDropped, tone: 'muted', hint: '워커 중단 등으로 재시도 한도를 초과해 중단된 검수 작업 수입니다.'},
    {key: 'publishTxns', label: '게시 진행', count: ledger.publishTxns, tone: toneForCount(ledger.publishTxns, 'blue'), hint: '원자적 게시가 진행 중인 트랜잭션 수입니다.', always: true},
    {key: 'refreshEvents', label: '원문 변경 대기', count: ledger.refreshEvents, tone: toneForCount(ledger.refreshEvents, 'blue'), hint: '원문 변경으로 자동 갱신을 기다리는 이벤트 수입니다.', always: true},
    {key: 'inboxPending', label: '인박스 대기', count: p.inboxPending, tone: 'blue', hint: '훅이 기록해 아직 원장에 흡수 전인 편집 이벤트 수입니다.'},
  ];
}

function dedupAndArchiveItems(
  ledger: WikiLedgerSummary,
  dedup: WikiDedupStatus | undefined,
  retiredCount: number | undefined,
  unconfirmedArchiveCount: number | undefined,
): StatusItem[] {
  const d = dedup ?? defaultDedup(ledger);
  const retired = retiredCount ?? 0;
  const unconfirmed = unconfirmedArchiveCount ?? 0;
  return [
    {key: 'dedupQueued', label: '중복 후보 대기', count: d.queued, tone: toneForCount(d.queued, 'blue'), hint: '자동 중복 판정을 기다리는 후보 쌍 수입니다.', always: true},
    {key: 'dedupClaimed', label: '중복 검토 중', count: d.claimed, tone: 'blue', hint: '백그라운드 worker가 현재 중복 여부를 판정·병합 중인 쌍 수입니다.'},
    {key: 'dedupMerged', label: '중복 병합 완료', count: d.merged, tone: 'green', hint: '고유 내용·출처·별칭을 보존 카드에 반영한 뒤 정리 완료된 중복 건수입니다.'},
    {key: 'dedupSeparate', label: '중복 아님·보존', count: d.keptSeparate, tone: 'muted', hint: '중복 아님·판정 유보로 기록되어 새 내용 관측 전까지 재호출을 생략하는 쌍 수입니다.'},
    {key: 'retired', label: '보관 후 카드 삭제 완료', count: retired, tone: toneForCount(retired, 'purple'), hint: '활성 위키 파일 제거와 보관·디렉터리 영속성이 확정된 삭제 영수증만 집계한 수입니다. 색인 반영은 별도의 백그라운드 동기화로 이어집니다.', always: true},
    {key: 'retiredUnconfirmed', label: '카드 보관본(삭제 미확정)', count: unconfirmed, tone: 'amber', hint: '.memvane/compile/retired-wiki/에 남아 있으나 확정 영수증이 없는 복구본(디렉터리 동기화 미확정·롤백·경합·이전 이력 미확인) 수입니다.'},
  ];
}

const WIDE_LAYOUT = '(min-width: 1200px)';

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

function openCard(targetId: TargetId, rel: string | null): void {
  const next = rel === null ? `#wiki?target=${encodeURIComponent(targetId)}` : cardHash(targetId, rel);
  if (next !== null && window.location.hash !== next) window.location.hash = next;
}

// ---------------------------------------------------------------- list

function CardBadges({card}: {card: WikiCardMeta}) {
  return (
    <div class="cell-badges">
      <Badge tone={statusTone(card.status)}>{card.status}</Badge>
      {card.staleReason !== null
        ? <Badge tone={STALE_BADGE[card.staleReason].tone} title={STALE_BADGE[card.staleReason].title}>{STALE_BADGE[card.staleReason].label}</Badge>
        : null}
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
      {card.overBudget ? <Badge tone="purple" title={OVER_BUDGET_HINT}>700토큰 초과</Badge> : null}
    </div>
  );
}

function CardList(props: {cards: readonly WikiCardMeta[]; active: string | null; onOpen: (rel: string) => void}) {
  if (props.cards.length === 0) return <div class="empty-note">조건에 맞는 카드가 없습니다.</div>;
  return (
    <div class="table-wrap wiki-list-scroll">
      <table>
        <thead><tr><th>카드</th><th>상태</th><th>토큰(추정)</th><th>수정</th></tr></thead>
        <tbody>
          {props.cards.map(card => (
            <tr
              key={card.rel}
              class={`clickable${props.active === card.rel ? ' selected-row' : ''}`}
              tabIndex={0}
              aria-selected={props.active === card.rel}
              onClick={() => props.onOpen(card.rel)}
              onKeyDown={event => {
                if (event.key === 'Enter') props.onOpen(card.rel);
              }}
            >
              <td>
                <div class="cell-name"><strong>{safeText(card.title)}</strong></div>
                <div class="cell-sub mono" title={safeText(card.rel)}>{safeText(card.rel)}</div>
              </td>
              <td><CardBadges card={card} /></td>
              <td class="mono num">{formatCount(card.tokens)}</td>
              <td class="nowrap" title={formatClock(card.updatedAt)}>{formatRelative(card.updatedAt)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RecheckPlan({plan}: {plan: WikiPipelineStatus['recheckPlan']}) {
  if (!plan) return null;
  const excluded = Object.values(plan.excluded).reduce((sum, count) => sum + count, 0);
  const open = (plan.states.plan_review ?? 0) + (plan.states.queued ?? 0) + (plan.states.deferred ?? 0);
  return (
    <div class="card-sub" aria-label="기존 카드 소급 검수 계획">
      <div>소급 검수 {formatCount(plan.eligible)}장 · 제외 {formatCount(excluded)}장</div>
      <div>현재 대기 또는 실행 중 {formatCount(open)}장</div>
      <div>정상 판정 최대 카드당 2회 · 총 {formatCount(plan.regularMax)}회</div>
      <div>전송 실패 및 중단 재시도 포함 최대 카드당 16회 · 총 {formatCount(plan.retryMax)}회</div>
      <div>공급자 한도 확인은 별도이며 실제 청구 여부는 공급자에 따라 달라집니다.</div>
      {plan.regenerationExtractMax > 0 ? (
        <div>인용 사전검사 실패로 재생성 · 추출 최대 {formatCount(plan.regenerationExtractMax)}회 · 첫 검수 최대 {formatCount(plan.regenerationFirstReviewMax)}회</div>
      ) : null}
    </div>
  );
}

function LedgerSummary(props: {
  ledger: WikiLedgerSummary;
  generatedSummary: WikiGeneratedSummary | undefined;
  pipelineStatus: WikiPipelineStatus | undefined;
  dedupStatus: WikiDedupStatus | undefined;
  retiredCount: number | undefined;
  retiredUnconfirmedCount: number | undefined;
  worktree: boolean;
  ledgerFrom: TargetId;
}) {
  const items = [
    ...pipelineItems(props.ledger, props.pipelineStatus),
    ...dedupAndArchiveItems(props.ledger, props.dedupStatus, props.retiredCount, props.retiredUnconfirmedCount),
  ].filter(item => item.always || item.count > 0);
  const coolingEngines = props.dedupStatus?.coolingEngines ?? [];
  const dedupCooling = Boolean(props.dedupStatus?.cooling) || coolingEngines.length > 0;
  return (
    <div class="wiki-ledger" aria-label="위키 원장 자동 처리 상태">
      <div class="card-sub wiki-auto-note">
        위키 생성·검수·재검수·중복 정리·1.x 이관은 백그라운드에서 자동 처리되며 대시보드를 닫아도 이어집니다.
      </div>
      <WikiV1MigrationBanner ledger={props.ledger} />
      <WikiGeneratedStatusBar summary={props.generatedSummary} />
      <RecheckPlan plan={props.pipelineStatus?.recheckPlan} />
      {props.worktree
        ? <Badge tone="amber" title={`ledger: ${props.ledgerFrom}`}>Compile·Backfill·위키 원장 기록은 main checkout 기준</Badge>
        : null}
      <div class="cell-badges" aria-label="원장 큐·중복·보관 현황">
        {items.map(item => (
          <Badge key={item.key} tone={item.tone} title={item.hint}>
            {item.label} {formatCount(item.count)}
          </Badge>
        ))}
        {dedupCooling ? (
          <Badge
            tone="amber"
            title={coolingEngines.length > 0
              ? `중복 판정 엔진 식힘 대기 중: ${coolingEngines.join(', ')}`
              : '중복 판정이 일시 식힘 대기 중이며 시간이 지나면 자동으로 재개됩니다.'}
          >
            중복 검토 보류(식힘 중)
          </Badge>
        ) : null}
      </div>
    </div>
  );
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

/** The card rel a frontmatter `related` entry names, or null when it is not a known card. */
function relatedRel(item: string, resolveCard: (name: string) => string | null): string | null {
  let clean = item.trim();
  if (clean.startsWith('[[') && clean.endsWith(']]')) clean = clean.slice(2, -2).split('|')[0]?.trim() ?? '';
  if (clean.startsWith('.memvane/wiki/')) clean = clean.slice('.memvane/wiki/'.length);
  if (clean === '') return null;
  const direct = resolveCard(clean);
  if (direct !== null) return direct;
  const stem = clean.split('/').pop()?.replace(/\.md$/, '') ?? '';
  const byStem = stem === '' ? null : resolveCard(stem);
  if (byStem !== null) return byStem;
  // A `.md` path outside the loaded list (filtered or truncated) still opens through the card endpoint.
  return clean.endsWith('.md') ? clean : null;
}

function Frontmatter({detail, targetId, resolveCard}: {
  detail: WikiCardDetail;
  targetId: TargetId;
  resolveCard: (name: string) => string | null;
}) {
  const front = detail.frontmatter;
  const revisions = Object.entries(front.sourceRevisions);
  return (
    <div class="table-wrap wiki-frontmatter">
      <table>
        <tbody>
          <tr><th>status</th><td><Badge tone={statusTone(front.status)}>{front.status}</Badge></td></tr>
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
          <tr>
            <th>related</th>
            <td>
              {front.related.length === 0 ? '—' : (
                <div class="cell-badges">
                  {front.related.map(item => {
                    const rel = relatedRel(item, resolveCard);
                    const href = rel === null ? null : cardHash(targetId, rel);
                    return href === null
                      ? <Badge key={item} tone="muted" mono>{safeText(item)}</Badge>
                      : <a key={item} href={href} class="badge badge-blue badge-btn mono" title={safeText(rel)}>{safeText(item)}</a>;
                  })}
                </div>
              )}
            </td>
          </tr>
          <tr><th>aliases</th><td>{front.aliases.length === 0 ? '—' : front.aliases.map(safeText).join(', ')}</td></tr>
        </tbody>
      </table>
    </div>
  );
}

function CardDetail(props: {
  detail: WikiCardDetail;
  overBudget: boolean;
  targetId: TargetId;
  resolveCard: (name: string) => string | null;
  openSource: string | null;
  onSource: (path: string) => void;
  discardedRecompile?: DiscardedRecompileHandlers | undefined;
  legacyReverify?: LegacyReverifyHandlers | undefined;
}) {
  const {detail, targetId} = props;
  const paths = sourcePaths(detail);
  return (
    <div class="wiki-detail">
      {props.overBudget ? <p class="card-sub">{OVER_BUDGET_HINT}</p> : null}
      <Frontmatter detail={detail} targetId={targetId} resolveCard={props.resolveCard} />
      <WikiVerifyStatusPanel
        key={`${detail.targetId}:${detail.rel}`}
        detail={detail}
        discardedRecompile={props.discardedRecompile}
        legacyReverify={props.legacyReverify}
      />
      {paths.length > 0 ? (
        <div class="card-actions wiki-sources">
          {paths.map(path => (
            <button
              key={path}
              type="button"
              class="btn btn-sm"
              aria-pressed={props.openSource === path}
              onClick={() => props.onSource(path)}
            >
              원문 보기 · <span class="mono">{safeText(path)}</span>
            </button>
          ))}
        </div>
      ) : null}
      {detail.blocks.length === 0 ? <div class="empty-note">본문이 비어 있습니다.</div> : null}
      {detail.blocks.map((block, index) => (
        <section key={index} class={`wiki-block wiki-block-${block.kind}`} aria-label={block.kind === 'auto' ? 'auto 블록' : '수동 블록'}>
          <div class="wiki-block-label">
            {block.kind === 'auto'
              ? <Badge tone="blue">auto 블록 · 자동 생성</Badge>
              : <Badge tone="purple">수동 보존 블록</Badge>}
          </div>
          <SafeMarkdown markdown={block.markdown} targetId={targetId} cardRel={detail.rel} resolveCard={props.resolveCard} />
        </section>
      ))}
    </div>
  );
}

function SourceView({source, onClose}: {source: Load<WikiSourceResponse>; onClose: () => void}) {
  const firstHighlight = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    firstHighlight.current?.scrollIntoView({block: 'center'});
  }, [source]);
  if (source.state === 'idle') return null;
  const header = (
    <div class="card-header">
      <div class="card-title">원문</div>
      <button type="button" class="btn btn-sm" onClick={onClose}>닫기</button>
    </div>
  );
  if (source.state === 'loading') return <section class="card wiki-source">{header}<div class="muted">불러오는 중…</div></section>;
  if (source.state === 'failed') return <section class="card wiki-source">{header}<div class="inline-error text-red">{safeText(source.message)}</div></section>;
  const data = source.data;
  const marked = (line: number) => data.highlights.some(span => line >= span.startLine && line <= span.endLine);
  const first = data.highlights[0]?.startLine ?? null;
  return (
    <section class="card wiki-source" aria-label="원문 나란히 보기">
      {header}
      <div class="card-sub mono">{safeText(data.rel)} · {formatCount(data.lines.length)}줄{data.truncated ? ' · 256 KiB에서 잘림' : ''}</div>
      <div class="code-block wiki-source-lines">
        {data.lines.map((text, index) => {
          const line = index + 1;
          const hit = marked(line);
          return (
            <div
              key={line}
              class={`src-line${hit ? ' src-line-hl' : ''}`}
              ref={line === first ? firstHighlight : null}
            >
              <span class="src-no muted">{line}</span>
              <span class="src-text">{hit ? <mark>{safeText(text)}</mark> : safeText(text)}</span>
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------- page

function WikiDetailActions({targetId, fromRecall}: {targetId: TargetId; fromRecall: boolean}) {
  return (
    <div class="cell-badges">
      {fromRecall
        ? <a class="btn btn-sm" href={routeHash({tab: 'recall', target: targetId})}>← Recall로 돌아가기</a>
        : null}
      <button type="button" class="btn btn-sm" onClick={() => openCard(targetId, null)}>닫기</button>
    </div>
  );
}

function useReloadableLoad<T>(
  key: string | null,
  reloadTick: number,
  fetcher: () => Promise<T>,
): Load<T> {
  const [state, setState] = useState<Load<T>>({state: 'idle'});
  const reqRef = useRef(0);
  const keyRef = useRef<string | null>(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  useEffect(() => {
    if (key === null) {
      reqRef.current += 1;
      keyRef.current = null;
      setState({state: 'idle'});
      return;
    }
    const request = ++reqRef.current;
    if (keyRef.current !== key) {
      keyRef.current = key;
      setState({state: 'loading'});
    }
    fetcherRef.current().then(
      data => {
        if (request === reqRef.current) setState({state: 'loaded', data});
      },
      error => {
        if (request === reqRef.current) setState({state: 'failed', message: failure(error)});
      },
    );
    return () => {
      reqRef.current += 1;
    };
  }, [key, reloadTick]);
  return state;
}

function PublicationCapacity({usage}: {usage: WikiPublicationUsage | null | undefined}) {
  if (!usage || usage.unselectedMembers === 0) return null;
  return (
    <p class="card-sub" role="status">
      게시 용량 보류 {usage.unselectedMembers.toLocaleString()}장 ({usage.unselectedBytes.toLocaleString()}바이트).
      게시 {usage.members.toLocaleString()}/{usage.totalMembers.toLocaleString()}장,
      {' '}{usage.bytes.toLocaleString()}/{usage.maxBytes.toLocaleString()}바이트.
    </p>
  );
}


function listKeyOf(targetId: TargetId | null, filter: WikiListFilter, q: string): string | null {
  return targetId === null ? null : `${targetId}\0${filter}\0${q}`;
}

function cardKeyOf(targetId: TargetId | null, activeCard: string | null): string | null {
  return targetId === null || activeCard === null ? null : `${targetId}\0${activeCard}`;
}

function WikiDetailSplit(props: {
  activeCard: string | null;
  overBudget: boolean;
  targetId: TargetId;
  fromRecall: boolean;
  detail: Load<WikiCardDetail>;
  source: Load<WikiSourceResponse>;
  sourcePath: string | null;
  detailRef: {current: HTMLDivElement | null};
  resolveCard: (name: string) => string | null;
  onSource: (path: string) => void;
  onCloseSource: () => void;
  discardedRecompile?: DiscardedRecompileHandlers | undefined;
  legacyReverify?: LegacyReverifyHandlers | undefined;
}) {
  if (props.activeCard === null) return null;
  const {detail} = props;
  return (
    <div class={`wiki-split${props.sourcePath !== null ? ' wiki-split-open' : ''}`} ref={props.detailRef}>
      <section class="card" aria-label="카드 상세">
        <div class="card-header">
          <div>
            <div class="card-title mono">{safeText(props.activeCard)}</div>
          </div>
          <WikiDetailActions targetId={props.targetId} fromRecall={props.fromRecall} />
        </div>
        {detail.state === 'loading' || detail.state === 'idle' ? <div class="muted">불러오는 중…</div> : null}
        {detail.state === 'failed' ? <div class="inline-error text-red">{safeText(detail.message)}</div> : null}
        {detail.state === 'loaded' ? (
          <CardDetail
            detail={detail.data}
            overBudget={props.overBudget}
            targetId={props.targetId}
            resolveCard={props.resolveCard}
            openSource={props.sourcePath}
            onSource={props.onSource}
            discardedRecompile={props.discardedRecompile}
            legacyReverify={props.legacyReverify}
          />
        ) : null}
      </section>
      <SourceView source={props.source} onClose={props.onCloseSource} />
    </div>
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

export function WikiPage({
  selected,
  refreshToken = 0,
  readOnly = false,
  loadList,
  loadCard,
  loadSource,
  previewRecompile,
  applyRecompile,
  onRecompiled,
  reverify,
}: WikiPageProps) {
  const targetId = selected?.targetId ?? null;
  const [filter, setFilter] = useState<WikiListFilter>('all');
  const [query, setQuery] = useState('');
  const [appliedQuery, setAppliedQuery] = useState('');
  const [sourcePath, setSourcePath] = useState<string | null>(null);
  const [source, setSource] = useState<Load<WikiSourceResponse>>({state: 'idle'});
  const activeCard = useCardParam(targetId);
  const fromRecall = new URLSearchParams(window.location.hash.split('?', 2)[1]).get('from') === 'recall';
  const detailRef = useRef<HTMLDivElement | null>(null);
  const sourceRequest = useRef(0);

  useEffect(() => {
    const timer = window.setTimeout(() => setAppliedQuery(query.trim()), SEARCH_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    setSourcePath(null);
    setSource({state: 'idle'});
  }, [targetId, activeCard]);

  // Narrow screens stack the detail under a list of up to 200 rows; bring it into view on open.
  // Wide screens show it beside the list, so only its top needs to be visible: a detail whose top
  // was scrolled above the scroll area (a long card read to its end) is brought back to its top,
  // since 'nearest' leaves an element taller than the viewport where it is.
  useEffect(() => {
    const element = detailRef.current;
    if (activeCard === null || element === null) return;
    const wide = typeof window.matchMedia === 'function' && window.matchMedia(WIDE_LAYOUT).matches;
    const scroller = element.closest('.main-scroll');
    const areaTop = scroller === null ? 0 : scroller.getBoundingClientRect().top;
    const topHidden = element.getBoundingClientRect().top < areaTop;
    element.scrollIntoView({block: wide && !topHidden ? 'nearest' : 'start'});
  }, [activeCard]);

  const listKey = listKeyOf(targetId, filter, appliedQuery);
  const list = useReloadableLoad(
    listKey,
    refreshToken,
    () => loadList(targetId as TargetId, {status: filter, q: appliedQuery, limit: LIST_LIMIT}),
  );
  const cardKey = cardKeyOf(targetId, activeCard);
  const detail = useReloadableLoad(
    cardKey,
    refreshToken,
    () => loadCard(targetId as TargetId, activeCard as string),
  );

  const cards = list.state === 'loaded' ? list.data.cards : [];
  const resolveCard = useMemo(() => {
    const byStem = new Map<string, string>();
    for (const card of cards) {
      const stem = card.rel.split('/').pop()?.replace(/\.md$/, '') ?? '';
      byStem.set(stem, byStem.has(stem) ? '' : card.rel);
    }
    return (name: string): string | null => {
      if (name.endsWith('.md') && cards.some(card => card.rel === name)) return name;
      const rel = byStem.get(name);
      return rel === undefined || rel === '' ? null : rel;
    };
  }, [cards]);

  const showSource = (path: string) => {
    if (targetId === null || detail.state !== 'loaded') return;
    if (sourcePath === path) {
      setSourcePath(null);
      setSource({state: 'idle'});
      return;
    }
    const request = ++sourceRequest.current;
    setSourcePath(path);
    setSource({state: 'loading'});
    loadSource(targetId, path, spansOf(detail.data.frontmatter.sourceSpans, path)).then(
      data => {
        if (request === sourceRequest.current) setSource({state: 'loaded', data});
      },
      error => {
        if (request === sourceRequest.current) setSource({state: 'failed', message: failure(error)});
      },
    );
  };

  if (selected === null || targetId === null) {
    return (
      <section class="card" aria-label="Wiki 카드 브라우저">
        <div class="card-title">Wiki 카드 브라우저</div>
        <div class="empty-note">왼쪽에서 프로젝트 또는 워크트리를 선택하면 그 체크아웃의 위키 카드를 보여 줍니다.</div>
      </section>
    );
  }

  const worktree = selected.kind === 'worktree';
  const open = activeCard !== null;
  const discardedRecompile = buildDiscardedRecompile(
    targetId, worktree, readOnly, detail, previewRecompile, applyRecompile, onRecompiled,
  );
  const legacyReverify = buildLegacyReverify(targetId, worktree, readOnly, detail, reverify);
  return (
    <div class={`wiki-layout${open ? ' wiki-layout-open' : ''}`}>
      <section class="card wiki-list-card" aria-label="Wiki 카드 목록">
        <div class="card-header">
          <div>
            <div class="card-title">Wiki 카드 · {safeText(selected.name)}</div>
            <div class="card-sub">카드와 원문은 선택한 체크아웃에서 읽습니다.</div>
          </div>
          <div class="card-actions">
            <Badge tone={worktree ? 'purple' : 'blue'}>{worktree ? 'linked worktree' : 'main'}</Badge>
          </div>
        </div>
        {list.state === 'loaded'
          ? (
            <LedgerSummary
              ledger={list.data.ledger}
              generatedSummary={list.data.generatedSummary}
              pipelineStatus={list.data.pipelineStatus}
              dedupStatus={list.data.dedupStatus}
              retiredCount={list.data.retiredCount}
              retiredUnconfirmedCount={list.data.retiredUnconfirmedCount ?? list.data.pipelineStatus?.retiredUnconfirmedCount}
              worktree={worktree}
              ledgerFrom={list.data.ledgerFrom}
            />
          )
          : worktree ? <Badge tone="amber">Compile·Backfill·위키 원장 기록은 main checkout 기준</Badge> : null}
        <PublicationCapacity usage={list.state === 'loaded' ? list.data.publicationUsage : null} />
        <ProjectSkipPaths key={targetId} targetId={targetId} worktree={worktree} readOnly={readOnly}
          refreshToken={refreshToken} onApplied={onRecompiled} />
        <div class="wiki-toolbar">
          <div class="card-actions" role="group" aria-label="카드 필터">
            {FILTERS.map(item => (
              <button
                key={item.id}
                type="button"
                class={`btn btn-sm${filter === item.id ? ' active' : ''}`}
                aria-pressed={filter === item.id}
                {...(item.title !== undefined ? {title: item.title} : {})}
                onClick={() => setFilter(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <input
            type="search"
            class="sidebar-search wiki-search"
            placeholder="제목·경로·본문 검색"
            aria-label="카드 검색"
            maxLength={256}
            value={query}
            onInput={event => setQuery((event.currentTarget as HTMLInputElement).value)}
          />
        </div>
        {list.state === 'loading' || list.state === 'idle' ? <div class="muted">불러오는 중…</div> : null}
        {list.state === 'failed' ? <div class="inline-error text-red">{safeText(list.message)}</div> : null}
        {list.state === 'loaded' ? (
          <>
            <CardList cards={list.data.cards} active={activeCard} onOpen={rel => openCard(targetId, rel)} />
            {list.data.truncated
              ? <div class="card-sub">목록이 {formatCount(LIST_LIMIT)}개에서 잘렸습니다. 필터나 검색으로 좁혀 보세요.</div>
              : null}
          </>
        ) : null}
      </section>
      <WikiDetailSplit
        activeCard={activeCard}
        overBudget={cards.some(card => card.rel === activeCard && card.overBudget)}
        targetId={targetId}
        fromRecall={fromRecall}
        detail={detail}
        source={source}
        sourcePath={sourcePath}
        detailRef={detailRef}
        resolveCard={resolveCard}
        onSource={showSource}
        onCloseSource={() => {
          setSourcePath(null);
          setSource({state: 'idle'});
        }}
        discardedRecompile={discardedRecompile}
        legacyReverify={legacyReverify}
      />
    </div>
  );
}
