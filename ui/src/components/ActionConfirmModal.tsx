import {useEffect} from 'preact/hooks';
import {safeText} from '../text';

export interface ConfirmItem {
  label: string;
  value: string;
}

export interface ActionConfirmModalProps {
  title: string;
  description: string;
  items?: readonly ConfirmItem[];
  listTitle?: string;
  list?: readonly string[];
  previewSha256?: string | null;
  warning?: string | null;
  confirmLabel: string;
  danger?: boolean;
  busy?: boolean;
  error?: string | null;
  secondaryLabel?: string | null;
  onSecondary?: () => void;
  onConfirm: () => void;
  onCancel: () => void;
}

function ModalKvList({items}: {items: readonly ConfirmItem[] | undefined}) {
  if (!items || items.length === 0) return null;
  return (
    <dl class="modal-kv">
      {items.map(item => (
        <>
          <dt class="muted">{safeText(item.label)}</dt>
          <dd class="mono">{safeText(item.value)}</dd>
        </>
      ))}
    </dl>
  );
}

function ModalBulletList({title, list}: {title: string | undefined; list: readonly string[] | undefined}) {
  if (!list || list.length === 0) return null;
  return (
    <div>
      {title ? <div class="card-sub">{safeText(title)}</div> : null}
      <ul class="modal-list">
        {list.map((entry, idx) => <li key={idx} class="mono">{safeText(entry)}</li>)}
      </ul>
    </div>
  );
}

function ModalFooter(props: {
  confirmLabel: string;
  danger: boolean;
  busy: boolean;
  secondaryLabel?: string | null;
  onSecondary?: () => void;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const toneClass = props.danger ? 'btn-danger' : 'btn-primary';
  const secondary = props.secondaryLabel && props.onSecondary ? (
    <button type="button" class="btn btn-sm" disabled={props.busy} onClick={props.onSecondary}>{props.secondaryLabel}</button>
  ) : null;
  return (
    <div class="modal-footer">
      <button type="button" class="btn btn-sm" disabled={props.busy} onClick={props.onCancel}>취소</button>
      {secondary}
      <button type="button" class={`btn btn-sm ${toneClass}`} disabled={props.busy} onClick={props.onConfirm}>
        {props.busy ? '실행 중…' : props.confirmLabel}
      </button>
    </div>
  );
}

export function ActionConfirmModal(props: ActionConfirmModalProps) {
  const busy = props.busy === true;
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy) props.onCancel();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, props]);

  const backdropClick = (event: MouseEvent) => {
    if (event.target === event.currentTarget && !busy) props.onCancel();
  };

  return (
    <div class="modal-backdrop" role="presentation" onClick={backdropClick}>
      <div class="modal-dialog" role="dialog" aria-modal="true" aria-label={props.title}>
        <h3 class="modal-title">{props.title}</h3>
        <p class="card-sub">{props.description}</p>
        <ModalKvList items={props.items} />
        <ModalBulletList title={props.listTitle} list={props.list} />
        {props.previewSha256 ? (
          <div class="card-sub mono" title={props.previewSha256}>
            previewSha256: {props.previewSha256.slice(0, 12)}…
          </div>
        ) : null}
        {props.warning ? <div class="pill pill-warn">{safeText(props.warning)}</div> : null}
        {props.error ? <div class="inline-error">{safeText(props.error)}</div> : null}
        <ModalFooter
          confirmLabel={props.confirmLabel}
          danger={props.danger === true}
          busy={busy}
          secondaryLabel={props.secondaryLabel ?? null}
          {...(props.onSecondary ? {onSecondary: props.onSecondary} : {})}
          onConfirm={props.onConfirm}
          onCancel={props.onCancel}
        />
      </div>
    </div>
  );
}
