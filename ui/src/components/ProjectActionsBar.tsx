import {useState} from 'preact/hooks';
import {syncTarget} from '../api/client';
import type {ReadOnlyReason, WorktreeNode} from '../api/types';
import {safeText} from '../text';

interface Props {
  selected: WorktreeNode;
  readOnly: boolean;
  readOnlyReason: ReadOnlyReason | null;
  onRefresh: () => void;
}

export function readOnlyHint(reason: ReadOnlyReason | null): string | undefined {
  if (reason === 'dev_checkout') return '개발 체크아웃에서는 쓰기 제어가 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 실행 중입니다.';
  return undefined;
}

const SYNC_HELP = '원문과 위키의 생성·수정·삭제를 반영하는 백그라운드 색인 동기화를 예약합니다.';
const WORKTREE_SYNC_HELP = ' 연결 워크트리에서 요청해도 같은 설치의 main 프로젝트를 기준으로 동기화를 예약합니다.';

export function ProjectActionsBar({selected, readOnly, readOnlyReason, onRefresh}: Props) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const queuedMessage = selected.kind === 'worktree'
    ? '같은 설치의 main 프로젝트 기준으로 색인 동기화 작업을 예약했습니다.'
    : '색인 동기화 작업을 예약했습니다.';
  const runSync = async () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    try {
      const result = await syncTarget(selected.targetId);
      setNotice(result.status === 'queued' ? queuedMessage : `동기화 상태: ${result.status}`);
      onRefresh();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '동기화 요청에 실패했습니다.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div class="action-row" aria-label="선택 대상 제어">
        <button
          type="button"
          class="btn btn-sm btn-primary"
          disabled={readOnly || busy}
          title={readOnly ? readOnlyHint(readOnlyReason) : SYNC_HELP}
          onClick={() => void runSync()}
        >
          {busy ? '요청 중…' : '색인 동기화 요청'}
        </button>
        <span class="card-sub">
          {SYNC_HELP}{selected.kind === 'worktree' ? WORKTREE_SYNC_HELP : ''}
        </span>
      </div>
      {notice ? <div class="action-feedback" role="status">{safeText(notice)}</div> : null}
      {error ? <div class="inline-error" role="alert">{safeText(error)}</div> : null}
    </>
  );
}
