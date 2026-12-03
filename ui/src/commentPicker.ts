// Element picker helper for UI feedback comments (no inline styles: uses CSS class toggle only).

import type {UiCommentElement} from './api/types';

export const PICK_HOVER_CLASS = 'ui-comment-pick-hover';
const CHROME_ATTR = '[data-ui-comments-chrome="true"]';
const MAX_SNIPPET = 120;

function trimText(raw: string | null | undefined, limit: number): string | null {
  if (!raw) return null;
  const normalized = raw.replace(/\s+/g, ' ').trim();
  if (!normalized) return null;
  return normalized.length > limit ? `${normalized.slice(0, limit - 1)}…` : normalized;
}

function selectorStep(node: Element): string {
  const tag = node.tagName.toLowerCase();
  const id = node.getAttribute('id');
  if (id && /^[A-Za-z_][A-Za-z0-9_-]{0,40}$/.test(id)) return `${tag}#${id}`;
  const aria = node.getAttribute('aria-label');
  if (aria) return `${tag}[aria-label="${aria.slice(0, 40).replace(/"/g, '')}"]`;
  const cls = [...node.classList].filter(c => c !== PICK_HOVER_CLASS && !c.startsWith('active')).slice(0, 2);
  return cls.length > 0 ? `${tag}.${cls.join('.')}` : tag;
}

export function describeElement(element: Element): UiCommentElement {
  const chain: string[] = [];
  let cursor: Element | null = element;
  while (cursor && cursor !== document.body && chain.length < 3) {
    chain.unshift(selectorStep(cursor));
    cursor = cursor.parentElement;
  }
  const ariaTarget = element.closest('[aria-label]');
  const ariaLabel = trimText(
    element.getAttribute('aria-label') ?? ariaTarget?.getAttribute('aria-label'),
    MAX_SNIPPET,
  );
  const titleText = trimText(element.closest('.card')?.querySelector('.card-title')?.textContent, 80);
  const bodySnippet = trimText(element.textContent, MAX_SNIPPET);
  return {
    selector: chain.join(' > ') || element.tagName.toLowerCase(),
    tag: element.tagName.toLowerCase(),
    ariaLabel: ariaLabel ?? titleText,
    textSnippet: bodySnippet,
  };
}

export function isPickerChrome(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest(CHROME_ATTR) !== null;
}

export function installElementPicker(
  onPick: (picked: UiCommentElement) => void,
  onCancel: () => void,
): () => void {
  let hovered: Element | null = null;
  const clearHover = () => {
    hovered?.classList.remove(PICK_HOVER_CLASS);
    hovered = null;
  };
  const onMove = (event: Event) => {
    if (isPickerChrome(event.target)) {
      clearHover();
      return;
    }
    if (!(event.target instanceof Element) || event.target === hovered) return;
    clearHover();
    hovered = event.target;
    hovered.classList.add(PICK_HOVER_CLASS);
  };
  const onClick = (event: MouseEvent) => {
    if (isPickerChrome(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    const target = event.target instanceof Element ? event.target : null;
    clearHover();
    if (target) onPick(describeElement(target));
  };
  const onKey = (event: KeyboardEvent) => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    clearHover();
    onCancel();
  };
  document.addEventListener('pointermove', onMove, true);
  document.addEventListener('click', onClick, true);
  window.addEventListener('keydown', onKey, true);
  return () => {
    clearHover();
    document.removeEventListener('pointermove', onMove, true);
    document.removeEventListener('click', onClick, true);
    window.removeEventListener('keydown', onKey, true);
  };
}
