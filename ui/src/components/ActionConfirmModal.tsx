import {useLayoutEffect, useRef} from 'preact/hooks';
import {safeText} from '../text';
import {Badge} from './Badge';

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

// The button that opened a dialog is disabled while its preview loads and has lost the focus by
// the time the dialog shows, so the last focused element is remembered as it gets the focus.
let lastFocused: HTMLElement | null = null;
document.addEventListener('focusin', event => {
  if (event.target instanceof HTMLElement && event.target.closest('dialog') === null) lastFocused = event.target;
});

export function ActionConfirmModal(props: ActionConfirmModalProps) {
  const busy = props.busy === true;
  const dialog = useRef<HTMLDialogElement | null>(null);
  // showModal() keeps the focus inside and makes the page behind inert.
  useLayoutEffect(() => {
    const element = dialog.current;
    const returnTo = lastFocused;
    element?.showModal();
    return () => {
      element?.close();
      if (returnTo?.isConnected) returnTo.focus();
    };
  }, []);

  const cancel = () => {
    if (!busy) props.onCancel();
  };
  // A second Escape closes a dialog natively even when `cancel` was prevented, so the key itself is handled.
  const onKeyDown = (event: KeyboardEvent) => {
    event.stopPropagation();
    if (event.key !== 'Escape') return;
    event.preventDefault();
    cancel();
  };
  // The dialog has no padding: a click on the element itself is a click on its backdrop.
  const onClick = (event: MouseEvent) => {
    event.stopPropagation();
    if (event.target === event.currentTarget) cancel();
  };

  return (
    <dialog ref={dialog} class="modal-dialog" aria-label={props.title} onKeyDown={onKeyDown} onClick={onClick}
      onCancel={event => {
        event.preventDefault();
        cancel();
      }}>
      <div class="modal-body">
        <h3 class="modal-title">{props.title}</h3>
        <p class="card-sub">{props.description}</p>
        <ModalKvList items={props.items} />
        <ModalBulletList title={props.listTitle} list={props.list} />
        {props.previewSha256 ? (
          <div class="card-sub mono" title={props.previewSha256}>
            previewSha256: {props.previewSha256.slice(0, 12)}…
          </div>
        ) : null}
        {props.warning ? <Badge tone="amber">{safeText(props.warning)}</Badge> : null}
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
    </dialog>
  );
}
