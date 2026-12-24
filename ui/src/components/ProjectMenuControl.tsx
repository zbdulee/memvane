import {useEffect, useRef, useState} from 'preact/hooks';
import {applyRestoreTarget, previewRestoreTarget, syncTarget} from '../api/client';
import type {ReadOnlyReason, RestoreActionPreview, WorktreeNode} from '../api/types';
import {navigate, parseRoute} from '../router';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';
import {readOnlyHint} from './ProjectActionsBar';

export interface ProjectMenuFeedback {
  kind: 'notice' | 'error';
  text: string;
}

interface Props {
  node: WorktreeNode;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  menuOpen: boolean;
  onMenuOpenChange: (open: boolean) => void;
  onFeedback: (feedback: ProjectMenuFeedback | null) => void;
  onSynced: () => void;
  onRestored: () => void;
}

function clearSelectedInstall(installId: string): void {
  const current = parseRoute(window.location.hash);
  if (current.target?.split(':')[0] === installId) navigate({tab: current.tab, target: null});
}

function errorMessage(failure: unknown, fallback: string): string {
  return failure instanceof Error && failure.message !== '' ? failure.message : fallback;
}

function enabledMenuItems(container: HTMLDivElement | null): HTMLButtonElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not(:disabled)'));
}

function focusItem(container: HTMLDivElement | null, index: number): void {
  const items = enabledMenuItems(container);
  if (items.length === 0) return;
  const clamped = ((index % items.length) + items.length) % items.length;
  items[clamped]?.focus();
}

function nextMenuIndex(key: string, current: number, total: number): number | null {
  if (key === 'ArrowDown') return (current + 1) % total;
  if (key === 'ArrowUp') return (current - 1 + total) % total;
  if (key === 'Home') return 0;
  if (key === 'End') return total - 1;
  return null;
}

function useMenuDismiss(
  open: boolean,
  wrapRef: {current: HTMLDivElement | null},
  onOutside: () => void,
  onEscape: () => void,
) {
  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) onOutside();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onEscape();
      }
    };
    document.addEventListener('pointerdown', onPointer);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onPointer);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, wrapRef, onOutside, onEscape]);
}

function useProjectActions(
  node: WorktreeNode,
  readOnly: boolean,
  onFeedback: (feedback: ProjectMenuFeedback | null) => void,
  onSynced: () => void,
  onRestored: () => void,
) {
  const [preview, setPreview] = useState<RestoreActionPreview | null>(null);
  const [busy, setBusy] = useState<'sync' | 'release' | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);
  const requestId = useRef(0);

  useEffect(() => {
    requestId.current += 1;
    setPreview(null);
    setBusy(null);
    setModalError(null);
  }, [node.targetId]);

  const requestSync = async () => {
    if (readOnly || busy !== null) return;
    const token = ++requestId.current;
    setBusy('sync');
    onFeedback(null);
    try {
      const result = await syncTarget(node.targetId);
      if (token !== requestId.current) return;
      const text = result.status === 'queued'
        ? 'laya-sync를 예약했습니다. 아직 게시된 것은 아닙니다. 색인이 실제로 게시되면 마지막 색인 게시 시각이 바뀝니다.'
        : `동기화 상태: ${result.status}`;
      onFeedback({kind: 'notice', text});
      onSynced();
    } catch (failure) {
      if (token === requestId.current) onFeedback({kind: 'error', text: errorMessage(failure, '색인 동기화 예약에 실패했습니다.')});
    } finally {
      if (token === requestId.current) setBusy(null);
    }
  };

  const openRelease = async () => {
    if (readOnly || busy !== null) return;
    const token = ++requestId.current;
    setBusy('release');
    setModalError(null);
    onFeedback(null);
    try {
      const next = await previewRestoreTarget(node.targetId);
      if (token === requestId.current) setPreview(next);
    } catch (failure) {
      if (token === requestId.current) onFeedback({kind: 'error', text: errorMessage(failure, '해제 범위를 불러오지 못했습니다.')});
    } finally {
      if (token === requestId.current) setBusy(null);
    }
  };

  const confirmRelease = async () => {
    if (preview === null || busy !== null || readOnly) return;
    const token = ++requestId.current;
    setBusy('release');
    setModalError(null);
    try {
      await applyRestoreTarget(preview.targetId, preview.previewSha256);
      if (token !== requestId.current) return;
      setPreview(null);
      clearSelectedInstall(preview.installId);
      onRestored();
    } catch (failure) {
      if (token === requestId.current) setModalError(errorMessage(failure, '프로젝트 설정을 해제하지 못했습니다.'));
    } finally {
      if (token === requestId.current) setBusy(null);
    }
  };

  const cancelRelease = () => {
    if (busy !== null) return;
    setPreview(null);
    setModalError(null);
  };

  return {preview, busy, modalError, requestSync, openRelease, confirmRelease, cancelRelease};
}

function handleTriggerKey(event: KeyboardEvent, menuOpen: boolean, close: () => void, openAt: (idx: number) => void) {
  if (event.key === 'ArrowDown' || event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    event.stopPropagation();
    if (menuOpen) close();
    else openAt(0);
    return;
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault();
    event.stopPropagation();
    openAt(-1);
    return;
  }
  if (event.key === 'Escape' && menuOpen) {
    event.preventDefault();
    event.stopPropagation();
    close();
  }
}

export function ProjectMenuControl({
  node,
  readOnly,
  readOnlyReason,
  menuOpen,
  onMenuOpenChange,
  onFeedback,
  onSynced,
  onRestored,
}: Props) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const focusEdge = useRef<number>(0);
  const actions = useProjectActions(node, readOnly, onFeedback, onSynced, onRestored);
  const menuId = `project-menu-${node.installId}`;
  const lock = readOnly ? readOnlyHint(readOnlyReason) : undefined;
  const disabled = readOnly || actions.busy !== null;

  const closeAndReturnFocus = () => {
    onMenuOpenChange(false);
    triggerRef.current?.focus();
  };

  useMenuDismiss(menuOpen, wrapRef, () => onMenuOpenChange(false), closeAndReturnFocus);

  useEffect(() => {
    if (menuOpen) focusItem(menuRef.current, focusEdge.current);
  }, [menuOpen]);

  const openMenuAt = (index: number) => {
    focusEdge.current = index;
    onMenuOpenChange(true);
  };

  const onMenuKeyDown = (event: KeyboardEvent) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeAndReturnFocus();
      return;
    }
    if (event.key === 'Tab') {
      onMenuOpenChange(false);
      return;
    }
    const items = enabledMenuItems(menuRef.current);
    if (items.length === 0) return;
    const current = items.indexOf(document.activeElement as HTMLButtonElement);
    const next = nextMenuIndex(event.key, current < 0 ? 0 : current, items.length);
    if (next !== null) {
      event.preventDefault();
      items[next]?.focus();
    }
  };

  return (
    <div class="tree-menu-wrap" ref={wrapRef}>
      <button
        ref={triggerRef}
        type="button"
        class={`btn btn-sm tree-menu-trigger${menuOpen ? ' active' : ''}`}
        aria-label={`${safeText(node.name)} 프로젝트 작업 메뉴`}
        aria-haspopup="menu"
        aria-expanded={menuOpen}
        aria-controls={menuId}
        title={`${safeText(node.name)} 프로젝트 작업 메뉴`}
        onClick={event => {
          event.stopPropagation();
          if (menuOpen) onMenuOpenChange(false);
          else openMenuAt(0);
        }}
        onKeyDown={event => handleTriggerKey(event, menuOpen, closeAndReturnFocus, openMenuAt)}
      >
        ···
      </button>
      {menuOpen ? (
        <div
          id={menuId}
          ref={menuRef}
          class="tree-menu"
          role="menu"
          aria-label={`${safeText(node.name)} 프로젝트 작업`}
          onKeyDown={onMenuKeyDown}
        >
          <button
            type="button"
            class="tree-menu-item"
            role="menuitem"
            disabled={disabled}
            title={lock ?? '원문과 위키에서 바뀐 내용을 색인에 반영하도록 laya-sync 작업을 예약합니다. 같은 설치의 main을 기준으로 합니다.'}
            onClick={event => {
              event.stopPropagation();
              closeAndReturnFocus();
              void actions.requestSync();
            }}
          >
            {actions.busy === 'sync' ? '동기화 예약 중…' : '색인 동기화 요청'}
          </button>
          <button
            type="button"
            class="tree-menu-item"
            role="menuitem"
            disabled={disabled}
            title={lock ?? '작업 폴더와 기존 색인은 그대로 두고 이 프로젝트의 MemVane 설정만 해제합니다.'}
            onClick={event => {
              event.stopPropagation();
              closeAndReturnFocus();
              void actions.openRelease();
            }}
          >
            {actions.busy === 'release' ? '해제 확인 중…' : '프로젝트 설정 해제'}
          </button>
        </div>
      ) : null}
      {actions.preview === null ? null : (
        <ActionConfirmModal
          title="프로젝트 설정 해제"
          description="이 프로젝트에서 MemVane 색인·Recall·학습을 중지할까요? 프로젝트 파일과 기존 색인 데이터는 보존됩니다."
          items={[
            {label: '프로젝트', value: node.name},
            {label: '프로젝트 경로', value: actions.preview.projectRoot},
            {label: '상태 경로', value: actions.preview.stateRoot},
          ]}
          previewSha256={actions.preview.previewSha256}
          confirmLabel="프로젝트 설정 해제"
          busy={actions.busy !== null}
          error={actions.modalError}
          danger
          onConfirm={() => void actions.confirmRelease()}
          onCancel={actions.cancelRelease}
        />
      )}
    </div>
  );
}
