import {useEffect, useId, useRef, useState} from 'preact/hooks';
import {ApiError, getRecallEditInput} from '../api/client';
import type {
  DryRunRecallResponse,
  HostName,
  InstallId,
  RecallEditInput,
  RecallEventItem,
  RecallOutcome,
  RecallStageTimings,
  RecallsResponse,
  SearchNeedMode,
  SearchNeedResult,
  TargetId,
  WorktreeNode,
} from '../api/types';
import {Badge, type Tone} from '../components/Badge';
import {formatClock, formatCount, formatMs, formatRelative, safeMultiline, safeText} from '../text';

// ---------------------------------------------------------------- props

/** One timeline request: `GET /api/installs/<installId>/recalls?hours=&outcome=&host=&target=`. */
export interface RecallQuery {
  installId: InstallId;
  hours: number;
  outcome: RecallOutcome | null;
  host: HostName | null;
  target: TargetId | null;
}

/** Body of `POST /api/targets/<targetId>/query-playground`. */
export interface PlaygroundRequest {
  prompt: string;
  useSemantic: boolean;
  useSelector: boolean;
  searchNeed?: SearchNeedMode;
  timeoutMs?: number;
}

export interface RecallPageProps {
  selected: WorktreeNode | null;
  loadRecalls: (query: RecallQuery) => Promise<RecallsResponse>;
  runPlayground: (targetId: TargetId, body: PlaygroundRequest) => Promise<DryRunRecallResponse>;
  /** Opens the card in the Wiki tab. */
  onOpenCard: (path: string) => void;
  /** Changes when new events arrived (SSE `events_updated`); the timeline reloads. */
  refreshToken?: number;
}

// ---------------------------------------------------------------- shared bits

const MAX_PROMPT_CHARS = 32768;
const HOURS = [1, 6, 24, 72, 168] as const;
const HOSTS: readonly HostName[] = ['claude', 'codex', 'hermes', 'gemini'];
const OUTCOMES: readonly RecallOutcome[] = ['served', 'empty', 'refused'];
const OUTCOME_TONE: Record<RecallOutcome, Tone> = {served: 'green', empty: 'muted', refused: 'red'};

function semanticTone(status: string | null): Tone {
  switch (status) {
    case 'complete':
      return 'green';
    case 'partial':
    case 'lexical_only':
      return 'amber';
    case 'provider_absent':
    case 'skipped':
    case null:
      return 'muted';
    default:
      return 'purple';
  }
}

function errorText(error: unknown): string {
  if (error instanceof ApiError) return `${error.code} (HTTP ${error.status})`;
  return error instanceof Error ? error.message : String(error);
}

type StyleMap = Record<string, string>;

/** Applies styles through the CSSOM (`style-src 'self'` allows no style attribute). */
function styled(styles: StyleMap) {
  return (el: HTMLElement | null) => {
    if (el === null) return;
    for (const [name, value] of Object.entries(styles)) el.style.setProperty(name, value);
  };
}

const ROW: StyleMap = {display: 'flex', 'flex-wrap': 'wrap', gap: '8px', 'align-items': 'center'};
const STACK: StyleMap = {display: 'flex', 'flex-direction': 'column', gap: '10px'};

function OutcomeBadge({outcome}: {outcome: string}) {
  const tone = (OUTCOMES as readonly string[]).includes(outcome) ? OUTCOME_TONE[outcome as RecallOutcome] : 'purple';
  return <Badge tone={tone}>{safeText(outcome) || '—'}</Badge>;
}

function SemanticBadge({status, covered, eligible}: {status: string | null; covered: number | null; eligible: number | null}) {
  const coverage = covered !== null && eligible !== null ? ` ${formatCount(covered)}/${formatCount(eligible)}` : '';
  return (
    <Badge tone={semanticTone(status)} mono title="semantic · vectorCoveredMembers/vectorEligibleMembers">
      {safeText(status ?? 'semantic —')}{coverage}
    </Badge>
  );
}

const NEED_DECISION_TONE: Record<string, Tone> = {
  search: 'green',
  skip: 'amber',
  shadow_skip: 'purple',
  unavailable: 'muted',
};

function NeedDecisionBadge({decision, rule}: {decision?: string | null | undefined; rule?: string | null | undefined}) {
  if (!decision) return null;
  const tone = NEED_DECISION_TONE[decision] ?? 'muted';
  return (
    <Badge tone={tone} mono title={rule ? `프롬프트 검색 게이트: ${safeText(rule)}` : '프롬프트 검색 게이트'}>
      게이트: {safeText(decision)}
    </Badge>
  );
}

function SearchNeedSummary({info}: {info: SearchNeedResult | null}) {
  if (info === null) return null;
  const probeText = info.probeMs !== null ? ` · ${formatMs(info.probeMs)}` : '';
  return (
    <div ref={styled(ROW)}>
      <strong>프롬프트 검색 게이트</strong>
      <NeedDecisionBadge decision={info.decision} rule={info.rule} />
      <span class="mono">{safeText(info.rule) || '—'}</span>
      <Badge tone="muted" mono>mode: {safeText(info.mode)}</Badge>
      <span class="card-sub mono">
        terms {formatCount(info.terms)} · atoms {formatCount(info.hit)}/{formatCount(info.atoms)} · rare {formatCount(info.rare)}{probeText}
      </span>
    </div>
  );
}

function CardLink({path, onOpenCard}: {path: string; onOpenCard: (path: string) => void}) {
  return (
    <button type="button" class="btn btn-sm mono" title={safeText(path)} onClick={() => onOpenCard(path)}>
      {safeText(path)}
    </button>
  );
}

// ---------------------------------------------------------------- latency bar

const STAGES: readonly {key: keyof RecallStageTimings; label: string; color: string; seconds?: true}[] = [
  {key: 'pinMs', label: 'pin', color: 'var(--accent)'},
  {key: 'lexicalMs', label: 'lexical', color: 'var(--green)'},
  {key: 'sourceCurrentnessMs', label: '원문 확인', color: 'var(--accent)'},
  {key: 'stillCurrentMs', label: 'stillCurrent', color: 'var(--text-muted)'},
  {key: 'checkoutMs', label: 'checkout', color: 'var(--amber)'},
  {key: 'queryEmbeddingMs', label: 'queryEmbedding', color: 'var(--purple)'},
  {key: 'semanticMs', label: 'semantic', color: 'var(--red)'},
  {key: 'selectorResidentSeconds', label: 'selectorResident', color: 'var(--recall-selector)', seconds: true},
];

const SOURCE_DROPS = [
  ['sourceCurrentnessDropped', '원문 검사 탈락'],
  ['sourceRevisionAbsent', '부재'],
  ['sourceRevisionChanged', '변경'],
  ['sourceRevisionUnverified', '검증 불능'],
  ['sourceRevisionOverBudget', '카드 예산 초과'],
  ['sourceRevisionTooLarge', '원문 크기 초과'],
  ['sourceRevisionTotalTooLarge', '원문 합계 초과'],
  ['sourceRevisionHookDeadline', '훅 마감'],
] as const;

function SourceDrops({timings}: {timings: RecallStageTimings}) {
  const labels = SOURCE_DROPS.flatMap(([key, label]) => {
    const count = timings[key];
    return typeof count === 'number' && count > 0 ? [`${label} ${formatCount(count)}장`] : [];
  });
  return labels.length ? <div class="cell-sub">{labels.join(' · ')}</div> : null;
}

function LatencyBar({timings, totalMs}: {timings: RecallStageTimings; totalMs: number | null}) {
  const parts: {id: string; label: string; color: string; ms: number}[] = STAGES.flatMap(stage => {
    const raw = timings[stage.key];
    if (raw === null || raw === undefined || !Number.isFinite(raw) || raw <= 0) return [];
    return [{id: stage.key, label: stage.label, color: stage.color, ms: stage.seconds === true ? raw * 1000 : raw}];
  });
  const staged = parts.reduce((sum, part) => sum + part.ms, 0);
  const scale = Math.max(staged, totalMs ?? 0);
  if (parts.length === 0 || scale <= 0) return <span class="muted">단계 시간 없음</span>;
  // Time the stages do not account for (hook start-up, I/O, rendering) as its own segment.
  const rest = totalMs === null ? 0 : totalMs - staged;
  if (rest >= 1) parts.push({id: 'overhead', label: '기타/오버헤드', color: 'var(--text-secondary)', ms: rest});
  return (
    <div class="recall-latency">
      <div class="recall-latency-bar" aria-hidden="true">
        {parts.map(part => (
          <span key={part.id} title={`${part.label} ${formatMs(part.ms)}`}
            ref={styled({width: `${((part.ms / scale) * 100).toFixed(2)}%`, background: part.color})} />
        ))}
      </div>
      <dl class="recall-latency-legend" aria-label="단계별 소요 시간">
        {parts.map(part => (
          <div key={part.id}>
            <dt><span aria-hidden="true" ref={styled({background: part.color})} />{part.label}</dt>
            <dd class="mono">{formatMs(part.ms)}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

// ---------------------------------------------------------------- timeline

function previewPosition(anchor: HTMLElement): StyleMap {
  const rect = anchor.getBoundingClientRect();
  const width = Math.min(520, window.innerWidth - 24);
  const left = Math.max(12, Math.min(rect.left, window.innerWidth - width - 12));
  return {width: `${width}px`, left: `${left}px`,
    ...(rect.top > window.innerHeight / 2
      ? {bottom: `${window.innerHeight - rect.top}px`}
      : {top: `${rect.bottom}px`})};
}

function EditInputPreview({installId, requestId}: {installId: InstallId; requestId: string}) {
  const anchor = useRef<HTMLButtonElement | null>(null);
  const id = useId();
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [position, setPosition] = useState<StyleMap>({});
  const [input, setInput] = useState<RecallEditInput | null | 'loading' | 'failed'>('loading');
  const showing = hovered || focused;

  useEffect(() => {
    if (!showing) return;
    const controller = new AbortController();
    setInput('loading');
    getRecallEditInput(installId, requestId, controller.signal).then(
      value => { if (!controller.signal.aborted) setInput(value); },
      () => { if (!controller.signal.aborted) setInput('failed'); },
    );
    return () => controller.abort();
  }, [installId, requestId, showing]);

  const place = () => {
    if (anchor.current !== null) setPosition(previewPosition(anchor.current));
  };

  const dismiss = () => {
    setHovered(false);
    setFocused(false);
  };

  return (
    <div class="recall-edit-preview-anchor" onMouseEnter={() => { place(); setHovered(true); }}
      onMouseLeave={() => setHovered(false)}>
      <button ref={anchor} type="button" class="btn btn-sm"
        aria-describedby={showing ? id : undefined}
        onFocus={() => { place(); setFocused(true); }} onBlur={() => setFocused(false)}
        onClick={() => { place(); setFocused(true); }}
        onKeyDown={event => { if (event.key === 'Escape') dismiss(); }}>
        편집 원문
      </button>
      {showing ? (
        <div id={id} class="recall-edit-preview" role="tooltip" ref={styled(position)}>
          <EditInputContent input={input} />
        </div>
      ) : null}
    </div>
  );
}

function EditInputContent({input}: {input: RecallEditInput | null | 'loading' | 'failed'}) {
  if (input === 'loading') return <span class="muted">편집 원문 불러오는 중…</span>;
  if (input === 'failed') return <span class="muted">편집 원문을 불러오지 못했습니다.</span>;
  if (input === null) return <span class="muted">저장된 편집 원문 없음</span>;
  return (
    <>
      <pre class="code-block">{safeMultiline(input.text)}</pre>
      {input.truncated ? <span class="muted">저장 한도까지 표시</span> : null}
    </>
  );
}

function TimelineRow({item, onOpenCard}: {item: RecallEventItem; onOpenCard: (path: string) => void}) {
  const edit = item.event === 'recall.edit';
  const hash = safeText(item.prompt.sha256);
  return (
    <tr>
      <td class="nowrap">
        <div title={formatClock(item.ts)}>{formatRelative(item.ts)}</div>
        <div class="cell-sub mono">{formatClock(item.ts)}</div>
      </td>
      <td>
        <div class="cell-badges">
          <Badge tone="muted">{item.host}</Badge>
          <Badge tone={edit ? "purple" : "muted"}>{edit ? "파일 편집" : "프롬프트"}</Badge>
        </div>
      </td>
      <td>
        <div class="cell-badges">
          <OutcomeBadge outcome={item.outcome} />
          <span class="mono">{safeText(item.reason)}</span>
        </div>
        {item.notes.length > 0
          ? <div class="cell-badges" ref={styled({'margin-top': '4px'})}>
            {item.notes.map(note => <Badge key={note} tone="muted" mono>{safeText(note)}</Badge>)}
          </div>
          : null}
      </td>
      <td>
        <div class="cell-badges">
          <SemanticBadge status={item.semantic} covered={item.vectorCoveredMembers} eligible={item.vectorEligibleMembers} />
          <NeedDecisionBadge decision={item.needDecision} rule={item.needRule} />
          {item.degraded.map(kind => <Badge key={kind} tone="amber" mono>degraded: {kind}</Badge>)}
        </div>
      </td>
      <td>
        <div class="recall-latency-total"><span class="muted">전체</span> <strong class="mono">{formatMs(item.totalMs)}</strong></div>
        <LatencyBar timings={item.timings} totalMs={item.totalMs} />
        <SourceDrops timings={item.timings} />
      </td>
      <td class="mono">
        <RecallInput item={item} hash={hash} />
      </td>
      <td>
        {item.cards.length === 0
          ? <span class="muted">—</span>
          : <div class="cell-badges">{item.cards.map(card => <CardLink key={card.path} path={card.path} onOpenCard={onOpenCard} />)}</div>}
      </td>
    </tr>
  );
}

function RecallInput({item, hash}: {item: RecallEventItem; hash: string}) {
  if (typeof item.editRequestId === 'string') {
    return <EditInputPreview installId={item.installId} requestId={item.editRequestId} />;
  }
  if (hash.length === 0) return <span class="muted">—</span>;
  return (
    <>
      <div>{formatCount(item.prompt.chars)}자</div>
      <div class="cell-sub" title={`입력 식별용 SHA-256 ${hash}`}>{hash.slice(0, 12)}</div>
    </>
  );
}

function Timeline({selected, loadRecalls, onOpenCard, refreshToken}: {
  selected: WorktreeNode;
  loadRecalls: RecallPageProps['loadRecalls'];
  onOpenCard: (path: string) => void;
  refreshToken: number;
}) {
  const [hours, setHours] = useState<number>(24);
  const [outcome, setOutcome] = useState<RecallOutcome | null>(null);
  const [host, setHost] = useState<HostName | null>(null);
  const [reload, setReload] = useState(0);
  const [items, setItems] = useState<RecallEventItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const latest = useRef(0);
  // The latest callback, so a parent re-render with a new closure does not refetch.
  const load = useRef(loadRecalls);
  load.current = loadRecalls;

  useEffect(() => {
    const ticket = ++latest.current;
    setLoading(true);
    setError(null);
    load.current({installId: selected.installId, hours, outcome, host, target: selected.targetId})
      .then(response => {
        if (ticket !== latest.current) return;
        setItems(response.items);
      })
      .catch((err: unknown) => {
        if (ticket !== latest.current) return;
        setError(errorText(err));
      })
      .finally(() => {
        if (ticket === latest.current) setLoading(false);
      });
  }, [selected.installId, selected.targetId, hours, outcome, host, reload, refreshToken]);

  return (
    <section class="card" aria-label="최근 Recall 타임라인">
      <div class="card-header">
        <div>
          <div class="card-title">최근 Recall 타임라인</div>
          <p class="card-sub">
            {safeText(selected.name)} · {selected.kind === 'main' ? 'main checkout' : 'linked worktree'} 기준. 프롬프트는 sha256·글자 수만 표시합니다.
          </p>
        </div>
        <div class="card-actions">
          <select aria-label="기간" value={String(hours)} onChange={event => setHours(Number(event.currentTarget.value))}>
            {HOURS.map(value => <option key={value} value={String(value)}>{value < 24 ? `${value}시간` : `${value / 24}일`}</option>)}
          </select>
          <select aria-label="outcome" value={outcome ?? ''}
            onChange={event => setOutcome(event.currentTarget.value === '' ? null : event.currentTarget.value as RecallOutcome)}>
            <option value="">모든 outcome</option>
            {OUTCOMES.map(value => <option key={value} value={value}>{value}</option>)}
          </select>
          <select aria-label="호스트" value={host ?? ''}
            onChange={event => setHost(event.currentTarget.value === '' ? null : event.currentTarget.value as HostName)}>
            <option value="">모든 호스트</option>
            {HOSTS.map(value => <option key={value} value={value}>{value}</option>)}
          </select>
          <button type="button" class="btn btn-sm" disabled={loading} onClick={() => setReload(value => value + 1)}>
            {loading ? '불러오는 중…' : '새로고침'}
          </button>
        </div>
      </div>
      {error !== null ? <div class="inline-error mono">타임라인을 불러오지 못했습니다: {safeText(error)}</div> : null}
      {items === null
        ? (error === null ? <div class="empty-note">불러오는 중…</div> : null)
        : items.length === 0
          ? <div class="empty-note">이 조건의 recall 이벤트가 없습니다.</div>
          : (
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>시각</th>
                    <th>호스트</th>
                    <th>outcome / reason / notes</th>
                    <th>semantic · degraded</th>
                    <th>단계별 지연</th>
                    <th>프롬프트</th>
                    <th>주입 카드</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((item, index) => <TimelineRow key={`${item.ts}-${item.session}-${index}`} item={item} onOpenCard={onOpenCard} />)}
                </tbody>
              </table>
            </div>
          )}
    </section>
  );
}

// ---------------------------------------------------------------- playground

interface StageCell {
  rank: number | null;
  value: number | null;
}

interface CompareRow {
  path: string;
  lexical: (StageCell | null)[];
  semantic: StageCell | null;
  fused: StageCell | null;
  picked: boolean;
  decision: string | null;
}

function compareRows(result: DryRunRecallResponse): CompareRow[] {
  const rows = new Map<string, CompareRow>();
  const lanes = result.lexicalLists.length;
  const row = (path: string): CompareRow => {
    let found = rows.get(path);
    if (found === undefined) {
      found = {path, lexical: Array.from({length: lanes}, () => null), semantic: null, fused: null, picked: false, decision: null};
      rows.set(path, found);
    }
    return found;
  };
  result.fusedList.forEach(item => { row(item.path).fused = {rank: item.rank, value: item.rrfScore}; });
  result.lexicalLists.forEach((lane, index) => lane.rows.forEach(item => {
    row(item.path).lexical[index] = {rank: item.rank, value: item.score};
  }));
  (result.semanticList ?? []).forEach(item => { row(item.path).semantic = {rank: item.rank, value: item.cosine}; });
  result.selectorResult.decisions.forEach(item => {
    const target = row(item.path);
    target.picked = item.picked;
    target.decision = item.reason;
  });
  const best = (entry: CompareRow) => Math.min(
    entry.fused?.rank ?? Infinity,
    entry.semantic?.rank ?? Infinity,
    ...entry.lexical.map(cell => cell?.rank ?? Infinity),
  );
  return [...rows.values()].sort((a, b) =>
    (a.fused?.rank ?? Infinity) - (b.fused?.rank ?? Infinity) || best(a) - best(b) || a.path.localeCompare(b.path));
}

function Cell({cell, digits}: {cell: StageCell | null; digits: number}) {
  if (cell === null) return <td class="muted">—</td>;
  return (
    <td class="mono nowrap">
      #{cell.rank ?? '?'} <span class="muted">{cell.value === null ? '—' : cell.value.toFixed(digits)}</span>
    </td>
  );
}

function StageTable({result, onOpenCard}: {result: DryRunRecallResponse; onOpenCard: (path: string) => void}) {
  const rows = compareRows(result);
  if (rows.length === 0) return <div class="empty-note">후보 카드가 없습니다.</div>;
  const lanes = result.lexicalLists;
  return (
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>카드</th>
            {lanes.length === 0
              ? <th>Lexical FTS5</th>
              : lanes.map((lane, index) => (
                <th key={index} title={safeText(lane.query)}>Lexical FTS5 {lanes.length > 1 ? `#${index + 1}` : ''} · bm25</th>
              ))}
            <th>Semantic · 코사인</th>
            <th>Hybrid RRF</th>
            <th>Selector</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr key={row.path} class={row.picked ? 'selected-row' : ''}>
              <td><CardLink path={row.path} onOpenCard={onOpenCard} /></td>
              {lanes.length === 0 ? <td class="muted">—</td> : row.lexical.map((cell, index) => <Cell key={index} cell={cell} digits={3} />)}
              <Cell cell={row.semantic} digits={4} />
              <Cell cell={row.fused} digits={5} />
              <td>
                {row.decision === null
                  ? <span class="muted">—</span>
                  : <Badge tone={row.picked ? 'green' : 'muted'} mono>{row.picked ? '최종 · ' : ''}{safeText(row.decision)}</Badge>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const GENERATION_CHARS = 14;

function GenerationBadge({generation}: {generation: string}) {
  const short = generation.length > GENERATION_CHARS ? `${generation.slice(0, GENERATION_CHARS)}…` : generation;
  return <Badge tone="muted" mono title={`generation ${safeText(generation)}`}>gen {safeText(short)}</Badge>;
}

const RUN_SHORTCUT = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ + Enter' : 'Ctrl + Enter';

function PlaygroundDownstream({result, onOpenCard}: {result: DryRunRecallResponse; onOpenCard: (path: string) => void}) {
  const selector = result.selectorResult;
  const decision = result.searchNeed?.decision;
  const dimmed = decision === 'skip' || decision === 'shadow_skip';
  return (
    <div class={dimmed ? 'stage-dimmed' : ''} ref={styled(STACK)}>
      {result.lexicalLists.length > 0 && (
        <div class="card-sub mono">
          {result.lexicalLists.map((lane, index) => (
            <div key={index}>FTS #{index + 1}: {safeText(lane.query) || '—'} ({formatCount(lane.rows.length)}건)</div>
          ))}
        </div>
      )}
      <div ref={styled(ROW)}>
        <strong>카드 Selector</strong>
        <Badge tone={selector.ran ? 'green' : 'muted'}>{selector.ran ? '실행됨' : '실행 안 함'}</Badge>
        <span class="mono">{safeText(selector.reason) || '—'}</span>
        {selector.checkpoint !== null ? <Badge tone="muted" mono>checkpoint {safeText(selector.checkpoint)}</Badge> : null}
        <span class="muted">최종 {formatCount(selector.final.length)}장</span>
      </div>
      <StageTable result={result} onOpenCard={onOpenCard} />
    </div>
  );
}

function PlaygroundResult({result, onOpenCard}: {result: DryRunRecallResponse; onOpenCard: (path: string) => void}) {
  const total = result.timings['totalMs'];
  return (
    <div ref={styled(STACK)}>
      <div class="cell-badges">
        <Badge tone="blue" mono>route: {safeText(result.route) || '—'}</Badge>
        {result.linked ? <Badge tone="purple">linked view</Badge> : null}
        <OutcomeBadge outcome={result.outcome} />
        <Badge tone="muted" mono>reason: {safeText(result.reason) || '—'}</Badge>
        <SemanticBadge status={result.semanticStatus} covered={result.vectorCoveredMembers} eligible={result.vectorEligibleMembers} />
        {result.fallbackReason !== null ? <Badge tone="amber" mono>fallback: {safeText(result.fallbackReason)}</Badge> : null}
        {result.generation !== null ? <GenerationBadge generation={result.generation} /> : null}
        {total !== undefined ? <Badge tone="muted" mono>{formatMs(total)}</Badge> : null}
      </div>
      {result.notes.length > 0
        ? <div class="cell-badges">{result.notes.map(note => <Badge key={note} tone="muted" mono>{safeText(note)}</Badge>)}</div>
        : null}
      <SearchNeedSummary info={result.searchNeed} />
      <PlaygroundDownstream result={result} onOpenCard={onOpenCard} />
    </div>
  );
}

function Playground({selected, runPlayground, onOpenCard}: {
  selected: WorktreeNode;
  runPlayground: RecallPageProps['runPlayground'];
  onOpenCard: (path: string) => void;
}) {
  const [prompt, setPrompt] = useState('');
  const [useSemantic, setUseSemantic] = useState(true);
  const [useSelector, setUseSelector] = useState(false);
  const [searchNeed, setSearchNeed] = useState<SearchNeedMode>('observe');
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<DryRunRecallResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const latest = useRef(0);

  useEffect(() => {
    latest.current += 1;
    setResult(null);
    setError(null);
    setRunning(false);
  }, [selected.targetId]);

  const trimmed = prompt.trim();
  const tooLong = prompt.length > MAX_PROMPT_CHARS;
  const run = () => {
    if (trimmed === '' || tooLong || running) return;
    const ticket = ++latest.current;
    setRunning(true);
    setError(null);
    runPlayground(selected.targetId, {prompt, useSemantic, useSelector, searchNeed})
      .then(response => {
        if (ticket === latest.current) setResult(response);
      })
      .catch((err: unknown) => {
        if (ticket === latest.current) setError(errorText(err));
      })
      .finally(() => {
        if (ticket === latest.current) setRunning(false);
      });
  };

  return (
    <section class="card" aria-label="Query Playground">
      <div class="card-header">
        <div>
          <div class="card-title">Query Playground</div>
          <p class="card-sub">부작용 없는 dry run: 이벤트 기록·wake·provider/selector 기동 없이 4단계 결과를 비교합니다.</p>
        </div>
      </div>
      <div ref={styled(STACK)}>
        <textarea
          aria-label="질의 프롬프트"
          rows={3}
          maxLength={MAX_PROMPT_CHARS}
          placeholder="recall에 보낼 프롬프트"
          value={prompt}
          onInput={event => setPrompt(event.currentTarget.value)}
          onKeyDown={event => {
            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) run();
          }}
          ref={styled({width: '100%', 'box-sizing': 'border-box', resize: 'vertical', padding: '8px 10px',
            background: 'var(--bg-input)', border: '1px solid var(--border)', 'border-radius': 'var(--radius-sm)',
            'font-family': 'var(--font-mono)', 'font-size': '12px', color: 'var(--text-primary)'})}
        />
        <div ref={styled(ROW)}>
          <label ref={styled(ROW)} title="useSemantic: 임베딩 코사인 단계를 함께 실행합니다">
            <input type="checkbox" checked={useSemantic} onChange={event => setUseSemantic(event.currentTarget.checked)} />
            Semantic 검색
          </label>
          <label ref={styled(ROW)} title="useSelector: 학습된 Selector로 최종 카드를 고릅니다">
            <input type="checkbox" checked={useSelector} onChange={event => setUseSelector(event.currentTarget.checked)} />
            카드 Selector 적용
          </label>
          <label ref={styled(ROW)} title="프롬프트 검색 게이트: 짧은 맞장구·단순 지시에서 위키 검색 생략 여부를 확인하거나 적용합니다">
            <span>프롬프트 검색 게이트</span>
            <select aria-label="프롬프트 검색 게이트 모드" value={searchNeed}
              onChange={event => setSearchNeed(event.currentTarget.value as SearchNeedMode)}>
              <option value="observe">관찰 (observe)</option>
              <option value="apply">적용 (apply)</option>
            </select>
          </label>
          <span class="muted mono">{formatCount(prompt.length)} / {formatCount(MAX_PROMPT_CHARS)}</span>
          <button type="button" class="btn" disabled={trimmed === '' || tooLong || running} onClick={run} title={RUN_SHORTCUT}>
            {running ? '실행 중…' : '실행'}
          </button>
          <span class="muted kbd-hint" aria-hidden="true"><kbd>{RUN_SHORTCUT}</kbd>로 실행</span>
        </div>
        {error !== null ? <div class="inline-error mono">dry run 실패: {safeText(error)}</div> : null}
        {result !== null ? <PlaygroundResult result={result} onOpenCard={onOpenCard} /> : null}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------- page

export function RecallPage({selected, loadRecalls, runPlayground, onOpenCard, refreshToken}: RecallPageProps) {
  if (selected === null) {
    return (
      <section class="card placeholder" aria-label="Recall 인스펙터">
        <div class="card-title">Recall 인스펙터 & Query Playground</div>
        <p class="card-sub">왼쪽에서 프로젝트나 워크트리를 선택하면 그 체크아웃의 recall 타임라인과 Playground가 열립니다.</p>
      </section>
    );
  }
  return (
    <>
      <Timeline key={selected.targetId} selected={selected} loadRecalls={loadRecalls} onOpenCard={onOpenCard} refreshToken={refreshToken ?? 0} />
      <Playground selected={selected} runPlayground={runPlayground} onOpenCard={onOpenCard} />
    </>
  );
}
