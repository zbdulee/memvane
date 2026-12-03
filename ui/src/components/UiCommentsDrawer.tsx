// Slide-over drawer for leaving UI feedback comments anchored to a view or picked element.

import {useState} from 'preact/hooks';
import type {UiComment, UiCommentContext, UiCommentElement, UiCommentStatus} from '../api/types';
import {formatClock, formatCount, safeMultiline, safeText} from '../text';
import {Badge} from './Badge';

export interface UiCommentsDrawerProps {
  open: boolean;
  picking: boolean;
  comments: readonly UiComment[];
  openCount: number;
  resolvedCount: number;
  loading: boolean;
  error: string | null;
  context: Partial<UiCommentContext>;
  picked: UiCommentElement | null;
  onClose: () => void;
  onTogglePick: () => void;
  onClearPicked: () => void;
  onCreate: (body: string) => Promise<void>;
  onToggleStatus: (id: string, next: UiCommentStatus) => Promise<void>;
  onDelete: (id: string) => Promise<void>;
  onNavigate: (hash: string) => void;
}

type Filter = 'open' | 'resolved' | 'all';

function formatForAgent(items: readonly UiComment[]): string {
  const lines = ['# MemVane UI 피드백 코멘트', ''];
  for (const item of items) {
    const ctx = item.context;
    const where = [ctx.tab ?? 'unknown', ctx.projectName, ctx.branch].filter(Boolean).join(' · ');
    lines.push(`- [${item.status}] (${item.id}) **${where}** \`${ctx.routeHash ?? ''}\``);
    if (ctx.element) {
      lines.push(`  - 요소: \`${ctx.element.selector}\`${ctx.element.ariaLabel ? ` (${ctx.element.ariaLabel})` : ''}`);
    }
    lines.push(`  - 내용: ${item.body}`);
  }
  return lines.join('\n');
}

function ElementPreview({element, onClear}: {element: UiCommentElement | null; onClear?: () => void}) {
  if (element === null) return null;
  return (
    <div class="comment-anchor">
      <div class="comment-anchor-head">
        <span class="mono">{safeText(element.selector)}</span>
        {onClear ? (
          <button type="button" class="btn btn-sm" onClick={onClear}>해제</button>
        ) : null}
      </div>
      {element.ariaLabel ? <div class="cell-sub">{safeText(element.ariaLabel)}</div> : null}
      {element.textSnippet ? <div class="cell-sub">{safeText(element.textSnippet)}</div> : null}
    </div>
  );
}

function CommentRow(props: {
  item: UiComment;
  busy: boolean;
  onToggleStatus: (id: string, next: UiCommentStatus) => void;
  onDelete: (id: string) => void;
  onNavigate: (hash: string) => void;
}) {
  const {item} = props;
  const ctx = item.context;
  const nextStatus: UiCommentStatus = item.status === 'open' ? 'resolved' : 'open';
  const where = [ctx.tab, ctx.projectName, ctx.branch].filter(Boolean).join(' · ');
  return (
    <article class="comment-item">
      <div class="comment-item-head">
        <Badge tone={item.status === 'open' ? 'amber' : 'green'}>
          {item.status === 'open' ? '열림' : '해결됨'}
        </Badge>
        <span class="muted mono">{safeText(item.id)}</span>
        <span class="muted">{formatClock(item.createdAt)}</span>
      </div>
      {where ? <div class="cell-sub">{safeText(where)}</div> : null}
      <ElementPreview element={ctx.element} />
      <p class="comment-body">{safeMultiline(item.body)}</p>
      <div class="card-actions">
        {ctx.routeHash ? (
          <button type="button" class="btn btn-sm" onClick={() => props.onNavigate(ctx.routeHash as string)}>
            위치로 이동
          </button>
        ) : null}
        <button type="button" class="btn btn-sm" disabled={props.busy}
          onClick={() => props.onToggleStatus(item.id, nextStatus)}>
          {item.status === 'open' ? '해결 표시' : '다시 열기'}
        </button>
        <button type="button" class="btn btn-sm btn-danger" disabled={props.busy}
          onClick={() => props.onDelete(item.id)}>
          삭제
        </button>
      </div>
    </article>
  );
}

function DrawerComposer(props: {
  picking: boolean;
  picked: UiCommentElement | null;
  context: Partial<UiCommentContext>;
  busy: boolean;
  onTogglePick: () => void;
  onClearPicked: () => void;
  onSubmit: (body: string) => Promise<boolean>;
}) {
  const [body, setBody] = useState('');
  const where = [props.context.tab, props.context.projectName, props.context.branch].filter(Boolean).join(' · ');
  const submit = async () => {
    const trimmed = body.trim();
    if (!trimmed || props.busy) return;
    if (await props.onSubmit(trimmed)) setBody('');
  };
  return (
    <div class="comment-composer">
      <div class="card-actions">
        <button type="button" class={`btn btn-sm${props.picking ? ' btn-primary' : ''}`}
          onClick={props.onTogglePick}>
          {props.picking ? '요소 선택 취소 (Esc)' : '화면 요소 찍기'}
        </button>
        <span class="cell-sub">{where ? safeText(where) : '현재 화면'}</span>
      </div>
      <ElementPreview element={props.picked} onClear={props.onClearPicked} />
      <textarea
        class="comment-textarea"
        rows={3}
        maxLength={2000}
        placeholder="어디가 어떻게 이상하거나 불편한지 적어 두세요 (Cmd/Ctrl+Enter 저장)"
        value={body}
        onInput={event => setBody((event.currentTarget as HTMLTextAreaElement).value)}
        onKeyDown={event => {
          if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') void submit();
        }}
      />
      <div class="card-actions">
        <button type="button" class="btn btn-sm btn-primary" disabled={props.busy || body.trim() === ''}
          onClick={() => void submit()}>
          {props.busy ? '저장 중…' : '코멘트 남기기'}
        </button>
      </div>
    </div>
  );
}

export function UiCommentsDrawer(props: UiCommentsDrawerProps) {
  const [filter, setFilter] = useState<Filter>('open');
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  if (!props.open) return null;

  const visible = filter === 'all' ? props.comments : props.comments.filter(item => item.status === filter);
  const runBusy = async (fn: () => Promise<void>) => {
    setBusy(true);
    setLocalError(null);
    try {
      await fn();
      return true;
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '요청에 실패했습니다.');
      return false;
    } finally {
      setBusy(false);
    }
  };
  const copyOpen = () => {
    const targets = props.comments.filter(item => item.status === 'open');
    if (targets.length === 0 || !navigator.clipboard) return;
    void navigator.clipboard.writeText(formatForAgent(targets)).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }, () => {});
  };

  return (
    <aside class="comments-drawer" data-ui-comments-chrome="true" aria-label="UI 피드백 코멘트">
      <div class="card-header">
        <div>
          <div class="card-title">UI 피드백 코멘트</div>
          <div class="cell-sub">열림 {formatCount(props.openCount)}건 · 해결 {formatCount(props.resolvedCount)}건</div>
        </div>
        <button type="button" class="btn btn-sm" onClick={props.onClose}>닫기</button>
      </div>
      <DrawerComposer
        picking={props.picking}
        picked={props.picked}
        context={props.context}
        busy={busy}
        onTogglePick={props.onTogglePick}
        onClearPicked={props.onClearPicked}
        onSubmit={text => runBusy(() => props.onCreate(text))}
      />
      <div class="card-actions">
        {(['open', 'resolved', 'all'] as const).map(tab => (
          <button key={tab} type="button" class={`btn btn-sm${filter === tab ? ' active' : ''}`}
            onClick={() => setFilter(tab)}>
            {tab === 'open' ? '열림' : tab === 'resolved' ? '해결됨' : '전체'}
          </button>
        ))}
        <button type="button" class="btn btn-sm" disabled={props.openCount === 0} onClick={copyOpen}>
          {copied ? '복사됨' : '에이전트용 복사'}
        </button>
      </div>
      {props.error ? <div class="inline-error">{safeText(props.error)}</div> : null}
      {localError ? <div class="inline-error">{safeText(localError)}</div> : null}
      {props.loading && visible.length === 0 ? <div class="empty-note">불러오는 중…</div> : null}
      {!props.loading && visible.length === 0 ? <div class="empty-note">표시할 코멘트가 없습니다.</div> : null}
      <div class="comments-list">
        {visible.map(item => (
          <CommentRow
            key={item.id}
            item={item}
            busy={busy}
            onToggleStatus={(id, next) => void runBusy(() => props.onToggleStatus(id, next))}
            onDelete={id => void runBusy(() => props.onDelete(id))}
            onNavigate={props.onNavigate}
          />
        ))}
      </div>
    </aside>
  );
}
