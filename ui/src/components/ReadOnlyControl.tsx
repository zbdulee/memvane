import {useState} from 'preact/hooks';
import {shutdownServer} from '../api/client';
import type {ReadOnlyReason, UiPreferences} from '../api/types';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

interface Props {
  preferences: UiPreferences | null;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  savePreferences: (changes: Partial<Pick<UiPreferences, 'autoOpenOnSessionStart' | 'readOnlyDefault'>>) => Promise<UiPreferences>;
  onSessionRefresh: () => void;
}

function lockLabel(reason: ReadOnlyReason | null): string | null {
  if (reason === 'dev_checkout') return '개발 체크아웃에서 실행 중이라 쓰기 제어가 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 시작되어 읽기 전용이 강제됩니다.';
  return null;
}

export function ReadOnlyControl({preferences, readOnly, readOnlyReason, savePreferences, onSessionRefresh}: Props) {
  const [saving, setSaving] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const locked = readOnlyReason === 'dev_checkout' || readOnlyReason === 'cli_flag';
  const lockText = lockLabel(readOnlyReason);

  const toggle = (next: boolean) => {
    setSaving(true);
    setError(null);
    savePreferences({readOnlyDefault: next}).then(
      () => { setSaving(false); onSessionRefresh(); },
      err => { setError(err instanceof Error ? err.message : '설정을 바꾸지 못했습니다.'); setSaving(false); },
    );
  };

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
      <div class="setting-row">
        <label title="readOnlyDefault">
          <input
            type="checkbox"
            checked={preferences?.readOnlyDefault !== false}
            disabled={preferences === null || saving || locked}
            onChange={event => toggle((event.currentTarget as HTMLInputElement).checked)}
          />{' '}
          기본 읽기 전용 안전 스위치 (readOnlyDefault)
        </label>
        <span class="muted">{readOnly ? '현재 읽기 전용' : '제어 활성화됨'}</span>
      </div>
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
