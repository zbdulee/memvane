import {useEffect, useRef, useState} from 'preact/hooks';
import {applyRestoreTarget, previewRestoreTarget} from '../api/client';
import type {ReadOnlyReason, RestoreActionPreview, WorktreeNode} from '../api/types';
import {navigate, parseRoute} from '../router';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';
import {readOnlyHint} from './ProjectActionsBar';

interface Props {
  node: WorktreeNode;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  onRestored: () => void;
}

function clearSelectedInstall(installId: string): void {
  const current = parseRoute(window.location.hash);
  if (current.target?.split(':')[0] === installId) navigate({tab: current.tab, target: null});
}

function errorMessage(failure: unknown, fallback: string): string {
  return failure instanceof Error ? failure.message : fallback;
}

export function ProjectReleaseControl({node, readOnly, readOnlyReason, onRestored}: Props) {
  const [preview, setPreview] = useState<RestoreActionPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestId = useRef(0);

  useEffect(() => {
    requestId.current += 1;
    setPreview(null);
    setBusy(false);
    setError(null);
  }, [node.targetId]);

  const open = async () => {
    const token = ++requestId.current;
    setBusy(true);
    setError(null);
    try {
      const next = await previewRestoreTarget(node.targetId);
      if (token === requestId.current) setPreview(next);
    } catch (failure) {
      if (token === requestId.current) setError(errorMessage(failure, '해제 범위를 불러오지 못했습니다.'));
    } finally {
      if (token === requestId.current) setBusy(false);
    }
  };

  const confirm = async () => {
    if (preview === null || busy || readOnly) return;
    const token = ++requestId.current;
    setBusy(true);
    setError(null);
    try {
      await applyRestoreTarget(preview.targetId, preview.previewSha256);
      if (token !== requestId.current) return;
      setPreview(null);
      clearSelectedInstall(preview.installId);
      onRestored();
    } catch (failure) {
      if (token === requestId.current) setError(errorMessage(failure, '프로젝트 설정을 해제하지 못했습니다.'));
    } finally {
      if (token === requestId.current) setBusy(false);
    }
  };

  const cancel = () => {
    if (busy) return;
    setPreview(null);
    setError(null);
  };

  return (
    <>
      <button
        type="button"
        class="btn btn-sm tree-release"
        disabled={readOnly || busy}
        title={readOnly ? readOnlyHint(readOnlyReason) : undefined}
        aria-label={`${safeText(node.name)} 프로젝트 설정 해제`}
        onClick={() => void open()}
      >
        프로젝트 설정 해제
      </button>
      {preview === null && error ? <span class="inline-error" role="alert">{safeText(error)}</span> : null}
      {preview === null ? null : (
        <ActionConfirmModal
          title="프로젝트 설정 해제"
          description="이 프로젝트에서 MemVane 색인·Recall·학습을 중지할까요? 프로젝트 파일과 기존 색인 데이터는 보존됩니다."
          items={[
            {label: '프로젝트', value: node.name},
            {label: '프로젝트 경로', value: preview.projectRoot},
            {label: '상태 경로', value: preview.stateRoot},
          ]}
          previewSha256={preview.previewSha256}
          confirmLabel="프로젝트 설정 해제"
          busy={busy}
          error={error}
          danger
          onConfirm={() => void confirm()}
          onCancel={cancel}
        />
      )}
    </>
  );
}
