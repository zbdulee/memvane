import type {ReadOnlyReason, WorktreeNode} from '../api/types';
import {formatClock, formatRelative, safeText} from '../text';

interface Props {
  selected: WorktreeNode;
}

export function readOnlyHint(reason: ReadOnlyReason | null): string | undefined {
  if (reason === 'dev_checkout') return '개발 체크아웃에서는 변경 기능이 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 실행 중입니다.';
  return undefined;
}

export function ProjectActionsBar({selected}: Props) {
  const scopeLabel = selected.kind === 'worktree' ? '연결 worktree · main 색인 공유' : 'main checkout 기준';
  const lastSync = selected.lastSyncAt === null
    ? '최근 24시간 색인 게시 없음'
    : `마지막 색인 게시 ${formatRelative(selected.lastSyncAt)}`;
  return (
    <div class="project-status-bar" role="status" aria-label="선택 대상 동기화·자동 유지보수 안내">
      <span>{scopeLabel}</span>
      <span title={selected.lastSyncAt === null ? '최근 24시간 안에 색인을 게시한 기록이 없습니다.' : formatClock(selected.lastSyncAt)}>
        {safeText(lastSync)}
      </span>
    </div>
  );
}

/** What the background sync does on its own and how to ask for one now. */
export function ProjectSyncHelp() {
  return (
    <p>
      평소처럼 편집하면 색인 동기화와 위키 생성·검수·중복 정리가 백그라운드에서 자동으로 실행됩니다.
      바로 스캔하도록 예약하려면 왼쪽 프로젝트 트리에서 해당 프로젝트의 <span class="mono">···</span> 메뉴에서{' '}
      <strong>색인 동기화 요청</strong>을 선택하세요. 같은 설치의 main을 기준으로{' '}
      <span class="mono">laya-sync</span> 작업을 예약만 합니다. 색인이 실제로 게시되면 마지막 색인 게시 시각이 바뀝니다.
    </p>
  );
}
