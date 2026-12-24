import {useState} from 'preact/hooks';
import {applyCleanup, previewCleanup} from '../api/client';
import type {CleanupPreviewResponse, CleanupScope} from '../api/types';
import {formatBytes} from '../pages/RuntimePage';
import {formatCount, safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

interface Props {
  readOnly: boolean;
  onCleaned: () => void;
}

function CleanupModal(props: {
  preview: CleanupPreviewResponse | null;
  readOnly: boolean;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const {preview} = props;
  if (preview === null) return null;
  const noop = preview.removableCount === 0 || props.readOnly || preview.previewSha256 === null;
  return (
    <ActionConfirmModal
      title={preview.scope === 'default' ? '해제된 상태·런타임 정리 확인' : '임베딩 런타임 세대 정리 확인'}
      description="활성 프로젝트와 사용이 확인된 런타임 세대는 건드리지 않습니다. 정리 대상으로 판정된 항목만 지웁니다."
      items={[
        {label: '제거 대상 수', value: `${formatCount(preview.removableCount)}개`},
        {label: '확보할 수 있는 용량', value: formatBytes(preview.reclaimableBytes)},
      ]}
      previewSha256={preview.previewSha256}
      warning={props.readOnly ? '읽기 전용 모드에서는 실행할 수 없습니다.' : null}
      confirmLabel={preview.removableCount > 0 ? '정리 실행' : '변경 없음 (닫기)'}
      danger={preview.removableCount > 0}
      busy={props.busy}
      error={props.error}
      onConfirm={() => (noop ? props.onCancel() : props.onConfirm())}
      onCancel={props.onCancel}
    />
  );
}

export function CleanupActionPanel({readOnly, onCleaned}: Props) {
  const [preview, setPreview] = useState<CleanupPreviewResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const openPreview = (scope: CleanupScope) => {
    setBusy(true);
    setNotice(null);
    setError(null);
    previewCleanup(scope).then(
      res => { setBusy(false); setPreview(res); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '정리 미리보기에 실패했습니다.'); },
    );
  };

  const confirm = () => {
    if (preview === null || preview.previewSha256 === null) return;
    setBusy(true);
    setError(null);
    applyCleanup(preview.scope, preview.previewSha256).then(
      res => {
        setBusy(false);
        setPreview(null);
        const applied = res.result.changesApplied;
        setNotice(`정리를 완료했습니다 (변경 ${typeof applied === 'number' ? formatCount(applied) : '0'}건).`);
        onCleaned();
      },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '정리 실행에 실패했습니다.'); },
    );
  };

  return (
    <>
      <div class="action-row" aria-label="상태 정리 제어">
        <button type="button" class="btn btn-sm" disabled={busy} onClick={() => openPreview('default')}>
          해제된 상태·런타임 정리 미리보기
        </button>
        <button type="button" class="btn btn-sm" disabled={busy} onClick={() => openPreview('index_runtime')}>
          임베딩 런타임 세대만 정리
        </button>
      </div>
      {notice ? <div class="action-feedback" role="status">{safeText(notice)}</div> : null}
      {error ? <div class="inline-error">{safeText(error)}</div> : null}
      <CleanupModal
        preview={preview} readOnly={readOnly} busy={busy} error={error}
        onConfirm={confirm} onCancel={() => !busy && setPreview(null)}
      />
    </>
  );
}
