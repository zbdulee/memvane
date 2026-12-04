import {useState} from 'preact/hooks';
import {shutdownServer} from '../api/client';
import type {ReadOnlyReason} from '../api/types';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

interface Props {
  readOnlyReason: ReadOnlyReason | null;
}

function lockLabel(reason: ReadOnlyReason | null): string | null {
  if (reason === 'dev_checkout') return '개발 체크아웃에서 실행 중이라 쓰기 제어가 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 시작되어 읽기 전용이 강제됩니다.';
  return null;
}

export function ReadOnlyControl({readOnlyReason}: Props) {
  const [saving, setSaving] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const lockText = lockLabel(readOnlyReason);

  const stop = () => {
    setSaving(true);
    setError(null);
    shutdownServer().then(
      () => { setSaving(false); setConfirmStop(false); },
      err => { setError(err instanceof Error ? err.message : '서버 종료에 실패했습니다.'); setSaving(false); },
    );
  };

  return (
    <>
      {lockText ? <p class="card-sub">{lockText}</p> : null}
      <div class="action-row">
        <button type="button" class="btn btn-sm btn-danger" disabled={saving} onClick={() => setConfirmStop(true)}>
          대시보드 서버 종료
        </button>
      </div>
      {error ? <div class="inline-error">{safeText(error)}</div> : null}
      {confirmStop ? (
        <ActionConfirmModal
          title="대시보드 서버 종료"
          description="로컬 대시보드 웹 서버를 종료합니다. 백그라운드 색인·학습 워커는 영향을 받지 않습니다."
          confirmLabel="서버 종료"
          danger
          busy={saving}
          error={error}
          onConfirm={stop}
          onCancel={() => !saving && setConfirmStop(false)}
        />
      ) : null}
    </>
  );
}
