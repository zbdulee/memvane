import type {SelectorTrainingHistory, SelectorTrainingProgress, WakeState} from '../api/types';
import {formatClock, formatCount, safeText} from '../text';
import {Badge, type Tone} from './Badge';

export type LearningWorkState = WakeState | 'idle' | 'unknown';

const WORK: Record<LearningWorkState, {label: string; tone: Tone}> = {
  running: {label: '학습 작업 실행 중', tone: 'muted'},
  waiting: {label: '학습 작업 대기', tone: 'muted'},
  deferred_for_resources: {label: '자원 부족으로 보류', tone: 'amber'},
  idle: {label: '대기열에 학습 작업 없음', tone: 'muted'},
  unknown: {label: '대기열 상태 확인 불가', tone: 'muted'},
};

const RESULT: Record<SelectorTrainingHistory['status'], string> = {
  trained: '학습 완료', evaluated: '검증 완료', applied: '적용됨', failed: '실패', rejected: '미적용',
};

export function SelectorTrainingStatus({state, progress}: {state: LearningWorkState; progress: SelectorTrainingProgress | null}) {
  const {label, tone} = WORK[state];
  return (
    <div class="selector-training-status">
      <Badge tone={tone}>{label}</Badge>
      {state === 'running' && progress === null ? <span class="card-sub">학습 진행률을 아직 확인할 수 없습니다.</span> : null}
      {state === 'running' && progress !== null ? (
        <div class="selector-training-meter">
          <span class="mono">{Math.floor(progress.completedGroups * 100 / progress.totalGroups)}%</span>
          <progress value={progress.completedGroups} max={progress.totalGroups} aria-label="Selector 학습 진행률" />
          <span class="card-sub">{formatCount(progress.completedGroups)} / {formatCount(progress.totalGroups)}단계</span>
        </div>
      ) : null}
    </div>
  );
}

export function SelectorTrainingLog({history}: {history: SelectorTrainingHistory[] | null}) {
  return (
    <details class="selector-training-history">
      <summary>최근 학습 이력{history === null ? '' : ` · ${formatCount(history.length)}건`}</summary>
      {history === null ? <p class="card-sub">학습 이력을 확인할 수 없습니다.</p>
        : history.length === 0 ? <p class="card-sub">기록된 학습 회차가 없습니다.</p>
        : <div class="table-wrap"><table>
          <thead><tr><th>시작 시각</th><th>회차</th><th>결과</th><th>학습 사례</th></tr></thead>
          <tbody>
            {history.map(row => (
              <tr key={row.cycleId}>
                <td>{formatClock(row.at)}</td>
                <td class="mono">{safeText(row.cycleId)}</td>
                <td>{RESULT[row.status]}</td>
                <td>{row.trainCases === null ? '—' : formatCount(row.trainCases)}</td>
              </tr>
            ))}
          </tbody>
        </table></div>}
    </details>
  );
}
