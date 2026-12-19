// Checkout state of a sidebar or overview row: label, dot color, default visibility
// and whether the per-checkout views can open it. The dot shows the checkout state
// only; the SLO stays in its own column and badge.

import type {CheckoutViewState, ProjectGroup, TargetId, WorktreeNode} from './api/types';
import type {Tone} from './components/Badge';

interface StateInfo {
  tone: Tone;
  label: string;
  title: string;
  /** Hidden until "해제·없는 체크아웃 보기" is on. */
  dormant: boolean;
}

export const CHECKOUT_STATE: Record<CheckoutViewState, StateInfo> = {
  ready: {tone: 'green', label: '정상', title: '레지스트리 active이고 route 증명이 맞는 체크아웃', dormant: false},
  view_preparing: {tone: 'amber', label: '준비 중', title: '첫 sync 게시를 기다리는 cold view', dormant: false},
  proof_failed: {tone: 'red', label: '증명 실패', title: '경로는 있지만 route 재증명에 실패한 체크아웃', dormant: false},
  unreadable: {tone: 'amber', label: '확인 불가', title: '체크아웃 경로를 읽을 수 없음(권한 등)', dormant: false},
  unknown: {tone: 'amber', label: '알 수 없음', title: '대시보드가 모르는 레지스트리 상태', dormant: false},
  path_missing: {tone: 'red', label: '경로 없음', title: '체크아웃 경로를 찾을 수 없음', dormant: true},
  released: {tone: 'muted', label: '해제됨', title: '온보딩 해제나 worktree 정리로 조회 대상에서 빠짐', dormant: true},
  moved: {tone: 'muted', label: '이동됨', title: '같은 경로에 다른 디렉터리가 들어섬(root inode 변경)', dormant: true},
  conflict: {tone: 'red', label: '충돌', title: '두 설치가 같은 경로를 주장해 어느 쪽도 조회 대상이 아님', dormant: true},
};

function reasonSuffix(node: WorktreeNode): string {
  if (node.stateReason === null) return '';
  return node.viewState === 'unknown' ? ` · 레지스트리 값: ${node.stateReason}` : ` · 이유 코드: ${node.stateReason}`;
}

export function stateTitle(node: WorktreeNode): string {
  return CHECKOUT_STATE[node.viewState].title + reasonSuffix(node);
}

export function pathLossDetails(node: WorktreeNode) {
  if (node.kind !== 'main' || node.viewState !== 'path_missing' || node.pathLoss === undefined) return null;
  if (node.pathLoss.status === 'pending') {
    return {label: '경로 없음 · 재확인 대기', retention: '색인 데이터 보존 중', recheckAt: node.pathLoss.recheckAt};
  }
  return {label: '등록 해제 확정', retention: '전용 색인 데이터 보존 중', recheckAt: null};
}

const PRESERVATION_REASONS = new Map([
  ['other_install', {label: '공유 참조', title: '다른 설치가 이 색인을 참조합니다'}],
  ['linked_checkout', {label: '공유 참조', title: '연결 체크아웃이 이 색인을 참조합니다'}],
  ['busy', {label: '사용 중', title: '색인을 사용하는 작업이 끝날 때까지 보류합니다'}],
  ['evidence_incomplete', {label: '확인 필요', title: '경로 또는 색인 참조를 확인하지 못했습니다'}],
  ['project_returned', {label: '경로 복귀', title: '기존 프로젝트 경로가 돌아왔습니다'}],
  ['project_replaced', {label: '경로 교체', title: '같은 경로에서 다른 디렉터리를 관측했습니다'}],
  ['clock_unproved', {label: '시각 확인 필요', title: '확인 가능한 시계로 유예 시간을 증명하지 못했습니다'}],
  ['registry_pending', {label: '등록 해제 대기', title: '경로 소실에 따른 등록 해제를 기다립니다'}],
]);

export function indexCleanupDetails(node: WorktreeNode) {
  if (node.kind !== 'main' || node.indexCleanup === undefined) return null;
  const cleanup = node.indexCleanup;
  if (cleanup.state === 'unavailable') return {label: '자동 정리 상태 확인 불가'};
  const title = cleanup.reason === null ? undefined : `사유 코드: ${cleanup.reason}`;
  switch (cleanup.state) {
    case 'observing':
      return {label: '전용 색인 정리 확인 대기', title};
    case 'scheduled':
      return {label: '전용 색인 정리 예정', title, timeLabel: '정리 기준 시각', at: cleanup.eligibleAt};
    case 'preserved': {
      const reason = cleanup.reason === null ? undefined : PRESERVATION_REASONS.get(cleanup.reason);
      return {label: `색인 데이터 보존 · ${reason?.label ?? '확인 필요'}`, title: reason?.title ?? title};
    }
    case 'interrupted':
      return {label: cleanup.reason === 'purge_irreversible' ? '일부 정리됨 · 복구 확인 필요' : '전용 색인 정리 미완료', title};
    case 'completed': {
      let label = '전용 색인 DB 정리 완료';
      if (cleanup.vectorCache === 'removed') label = '전용 색인 DB와 벡터 캐시 정리 완료';
      if (cleanup.vectorCache === 'preserved') label = '전용 색인 DB 정리 완료 · 벡터 캐시 보존';
      return {label, title, timeLabel: '정리 완료 시각', at: cleanup.completedAt};
    }
  }
}

export function isDormant(node: WorktreeNode): boolean {
  return CHECKOUT_STATE[node.viewState].dormant;
}

/** Only these states pass the server's target proof; the others answer 404 or 409. */
export function isServable(node: WorktreeNode): boolean {
  return node.viewState === 'ready' || node.viewState === 'view_preparing';
}

/** Tooltip of a disabled selection or shortcut. */
export function unservableTitle(node: WorktreeNode): string {
  return `조회할 수 없는 체크아웃(상태: ${CHECKOUT_STATE[node.viewState].label})${reasonSuffix(node)}`;
}

/** The branch cell: the branch of a live checkout, the state label of a dormant one. */
export function branchText(node: WorktreeNode): string {
  return isDormant(node) ? CHECKOUT_STATE[node.viewState].label : `⎇ ${node.branch}`;
}

export function dotTone(node: WorktreeNode): Tone {
  return CHECKOUT_STATE[node.viewState].tone;
}

/**
 * The rows of `nodes` that show: every non-dormant row, the selected row, and a dormant
 * main that still has a shown worktree (as its group header); with `showDormant`, all.
 */
export function shownNodes(
  projects: readonly ProjectGroup[],
  nodes: readonly WorktreeNode[],
  showDormant: boolean,
  selected: TargetId | null,
): WorktreeNode[] {
  if (showDormant) return [...nodes];
  const keep = (node: WorktreeNode) => !isDormant(node) || node.targetId === selected;
  const headed = new Set(projects
    .filter(group => group.worktrees.some(node => nodes.includes(node) && keep(node)))
    .map(group => group.main.targetId));
  return nodes.filter(node => keep(node) || (node.kind === 'main' && headed.has(node.targetId)));
}

export function dormantToggleLabel(count: number, shown: boolean): string {
  return shown ? `해제·없는 체크아웃 ${count}개 숨기기` : `해제·없는 체크아웃 ${count}개 보기`;
}

// The numbers follow MISSING_GRACE_SECONDS, MISSING_OBSERVATIONS and
// OBSERVATION_GAP_SECONDS in memvane/registry/memvane_registry.py; the toggle shows
// before any row, so no per-node DTO carries them. memvane/ui/tests/dormant-toggle.test.mjs
// compares them.
export const DORMANT_TOGGLE_TITLE = '경로 없음·해제됨·이동됨·충돌 상태의 체크아웃. '
  + '경로 없음 main은 최초 소실 뒤 24시간이 지나고 60초 이상 떨어진 관측 2회를 거쳐 등록 해제되고, '
  + '전용 색인은 별도 확인을 통과하면 자동 정리됩니다.';
