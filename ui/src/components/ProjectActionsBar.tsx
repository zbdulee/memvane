import type {ReadOnlyReason, WorktreeNode} from '../api/types';
import {formatClock, formatRelative, safeText} from '../text';
import {Badge} from './Badge';

interface Props {
  selected: WorktreeNode;
}

export function readOnlyHint(reason: ReadOnlyReason | null): string | undefined {
  if (reason === 'dev_checkout') return '개발 체크아웃에서는 쓰기 제어가 잠겨 있습니다.';
  if (reason === 'cli_flag') return '--read-only 모드로 실행 중입니다.';
  return undefined;
}

export function ProjectActionsBar({selected}: Props) {
  const scopeLabel = selected.kind === 'worktree' ? 'linked worktree · main 색인 공유' : 'main checkout 기준';
  const lastSync = selected.lastSyncAt === null
    ? '게시 완료 기록 없음'
    : `마지막 게시 완료 ${formatRelative(selected.lastSyncAt)}`;
  return (
    <div class="project-status-bar" role="status" aria-label="선택 대상 동기화·자동 유지보수 안내">
      <div class="cell-badges">
        <Badge tone={selected.kind === 'worktree' ? 'purple' : 'blue'}>{scopeLabel}</Badge>
        <Badge
          tone="muted"
          title={selected.lastSyncAt === null ? '아직 wake.sync 게시 완료 기록이 없습니다.' : formatClock(selected.lastSyncAt)}
        >
          {safeText(lastSync)}
        </Badge>
      </div>
      <div class="card-sub">
        일반 편집 후 색인 동기화와 위키 생성·검수·중복 정리는 백그라운드에서 자동 실행됩니다.
        즉시 스캔을 예약하려면 왼쪽 프로젝트 트리의 해당 프로젝트 <span class="mono">···</span> 메뉴에서{' '}
        <strong>색인 동기화 요청</strong>을 선택하세요. 요청은 같은 설치의 main 기준{' '}
        <span class="mono">laya-sync</span> 예약이며 실제 게시 완료는 마지막 동기화 시각 갱신으로 확인합니다.
      </div>
    </div>
  );
}
