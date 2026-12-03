import {useState} from 'preact/hooks';
import {applyRestoreTarget, previewRestoreTarget, syncTarget} from '../api/client';
import type {ReadOnlyReason, RestoreActionPreview, WorktreeNode} from '../api/types';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';
import {ProjectSettingsModal} from './ProjectSettingsModal';

interface Props {
  selected: WorktreeNode | null;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  onRefresh: () => void;
}

export function readOnlyHint(reason: ReadOnlyReason | null): string | undefined {
  if (reason === 'dev_checkout') return '개발 체크아웃에서는 쓰기 제어가 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 실행 중입니다.';
  if (reason === 'preference') return 'Runtime 탭 대시보드 설정에서 읽기 전용을 해제하면 실행할 수 있습니다.';
  return undefined;
}

function ActionButtons(props: {
  isMain: boolean;
  readOnly: boolean;
  busy: boolean;
  hint: string | undefined;
  onSync: () => void;
  onEdit: () => void;
  onRestore: () => void;
}) {
  return (
    <div class="action-row" aria-label="선택 대상 제어">
      <button type="button" class="btn btn-sm btn-primary" disabled={props.readOnly || props.busy} title={props.hint} onClick={props.onSync}>
        {props.busy ? '요청 중…' : '지금 동기화'}
      </button>
      {props.isMain ? (
        <button type="button" class="btn btn-sm" disabled={props.busy} onClick={props.onEdit}>
          프로젝트 설정
        </button>
      ) : null}
      {props.isMain ? (
        <button type="button" class="btn btn-sm btn-danger" disabled={props.readOnly || props.busy} title={props.hint} onClick={props.onRestore}>
          온보딩 해제
        </button>
      ) : null}
    </div>
  );
}

function RestoreConfirmModal(props: {
  preview: RestoreActionPreview | null;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  if (props.preview === null) return null;
  return (
    <ActionConfirmModal
      title="프로젝트 온보딩 해제"
      description="이 프로젝트의 MemVane 선택을 해제합니다. 기존 저장소 파일과 state DB는 삭제하지 않습니다."
      items={[
        {label: '프로젝트 경로', value: props.preview.projectRoot},
        {label: '상태 경로', value: props.preview.stateRoot},
      ]}
      previewSha256={props.preview.previewSha256}
      confirmLabel="온보딩 해제 실행"
      danger
      busy={props.busy}
      error={props.error}
      onConfirm={props.onConfirm}
      onCancel={props.onCancel}
    />
  );
}

export function ProjectActionsBar({selected, readOnly, readOnlyReason, onRefresh}: Props) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editingSettings, setEditingSettings] = useState(false);
  const [restorePreview, setRestorePreview] = useState<RestoreActionPreview | null>(null);

  if (selected === null || selected.viewState !== 'ready') return null;

  const runSync = () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    syncTarget(selected.targetId).then(
      res => {
        setBusy(false);
        setNotice(res.status === 'queued' ? 'laya-sync 작업이 대기열에 등록되었습니다.' : `동기화 상태: ${res.status}`);
        onRefresh();
      },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '동기화 요청에 실패했습니다.'); },
    );
  };

  const openRestore = () => {
    setBusy(true);
    setError(null);
    previewRestoreTarget(selected.targetId).then(
      preview => { setBusy(false); setRestorePreview(preview); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '미리보기에 실패했습니다.'); },
    );
  };

  const confirmRestore = () => {
    if (restorePreview === null) return;
    setBusy(true);
    setError(null);
    applyRestoreTarget(restorePreview.targetId, restorePreview.previewSha256).then(
      () => { setBusy(false); setRestorePreview(null); setNotice('프로젝트 온보딩이 해제되었습니다.'); onRefresh(); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '온보딩 해제에 실패했습니다.'); },
    );
  };

  return (
    <>
      <ActionButtons
        isMain={selected.kind === 'main'}
        readOnly={readOnly}
        busy={busy}
        hint={readOnly ? readOnlyHint(readOnlyReason) : undefined}
        onSync={runSync}
        onEdit={() => setEditingSettings(true)}
        onRestore={openRestore}
      />
      {notice ? <div class="action-feedback" role="status">{safeText(notice)}</div> : null}
      {error ? <div class="inline-error">{safeText(error)}</div> : null}
      {editingSettings ? (
        <ProjectSettingsModal
          targetId={selected.targetId}
          readOnly={readOnly}
          onClose={() => setEditingSettings(false)}
          onSaved={() => { setNotice('프로젝트 설정이 저장되었습니다.'); onRefresh(); }}
        />
      ) : null}
      <RestoreConfirmModal
        preview={restorePreview}
        busy={busy}
        error={error}
        onConfirm={confirmRestore}
        onCancel={() => !busy && setRestorePreview(null)}
      />
    </>
  );
}
