import type {SloBreach, SloVerdict} from '../api/types';
import {formatCount, formatMs, safeText} from '../text';
import {Badge} from './Badge';

const JUDGMENTS = {
  over: {label: '기준 초과', tone: 'red'},
  ok: {label: '정상', tone: 'green'},
  'no-data': {label: '표본 부족', tone: 'muted'},
} as const;

const LINES: Readonly<Record<string, string>> = {
  hook: 'Recall 응답 시간',
  'hook+selector': 'Selector 포함 응답 시간',
  stage: 'Recall 단계별 지연',
  semantic: '의미 검색',
  selector: 'Selector',
  dedup: '카드 반복 주입',
  sync: '색인 동기화',
  contention: '학습과 다른 작업의 경합',
  failed: '원인 코드가 없는 실패',
  learning: '원인 코드가 없는 학습 보류',
};

const UPPER_LIMITS: readonly [string, string, string, (value: number) => string][] = [
  ['p50', 'targetP50', 'p50', formatMs],
  ['p95', 'targetP95', 'p95', formatMs],
  ['pin', 'pinTarget', '색인 고정 p50', formatMs],
  ['lexical', 'lexicalTarget', '키워드 검색 p50', formatMs],
  ['stillCurrent', 'stillCurrentTarget', '최신성 확인 p50', formatMs],
  ['checkout', 'checkoutTarget', '체크아웃 확인 p50', formatMs],
  ['p95Seconds', 'targetSeconds', '게시 대기 p95', seconds],
  ['oldestUnansweredSeconds', 'targetSeconds', '가장 오래 기다린 요청', seconds],
  ['failedRun', 'failedRunTarget', '연속 실패', value => `${formatCount(value)}회`],
  ['overBudget', 'overBudgetTarget', 'Selector 시간 초과 비율', percent],
  ['repeated', 'repeatedTarget', '반복 주입 비율', percent],
  ['syncWaitP50Seconds', 'targetSyncWaitP50Seconds', '동기화 대기 p50', seconds],
  ['syncWaitOpenSeconds', 'targetSyncWaitP50Seconds', '진행 중 동기화 대기', seconds],
];

const ZERO_LIMITS: Readonly<Record<string, readonly [string, string][]>> = {
  semantic: [
    ['deferred_cache_building', '캐시 빌드 보류'],
    ['vectorCacheInconsistent', '벡터 캐시 불일치'],
  ],
  contention: [['recall', 'Recall 경합']],
  failed: [['withoutReason', '원인 코드 누락 실패']],
  learning: [['withoutReason', '원인 코드 누락 학습 보류']],
};

function seconds(value: number) {
  return `${value}초`;
}

function percent(value: number) {
  return `${Math.round(value * 10000) / 100}%`;
}

function upperLimitBreaches(row: SloBreach): string[] {
  return UPPER_LIMITS.flatMap(([key, limit, label, format]) => {
    const actual = row[key];
    const target = row[limit];
    const eligible = row.line !== 'stage' || row[`${key}Status`] === 'over';
    return eligible && typeof actual === 'number' && typeof target === 'number' && actual > target
      ? [`${label} ${format(actual)} / 기준 ${format(target)}`] : [];
  });
}

function lowerLimitBreaches(row: SloBreach): string[] {
  if (row.line !== 'semantic') return [];
  return ([['complete', '완료율'], ['arena', 'Arena 사용률']] as const).flatMap(([key, label]) => {
    const actual = row[key];
    const target = row[`${key}Target`];
    return typeof actual === 'number' && typeof target === 'number' && actual < target
      ? [`${label} ${percent(actual)} / 기준 ${percent(target)}`] : [];
  });
}

function zeroLimitBreaches(row: SloBreach): string[] {
  const rules = Object.hasOwn(ZERO_LIMITS, row.line) ? ZERO_LIMITS[row.line] : undefined;
  if (rules === undefined) return [];
  return rules.flatMap(([key, label]) => {
    const actual = row[key];
    return typeof actual === 'number' && actual > 0 ? [`${label} ${formatCount(actual)}건 / 기준 0건`] : [];
  });
}

function measurements(row: SloBreach): string[] {
  const values = [
    ...upperLimitBreaches(row),
    ...lowerLimitBreaches(row),
    ...zeroLimitBreaches(row),
  ];
  if (values.length > 0) return values;
  return Object.entries(row).flatMap(([key, value]) =>
    key !== 'n' && typeof value === 'number' ? [`${safeText(key)} ${value}`] : [],
  );
}

export function SloStatus({slo, breaches = []}: {slo: SloVerdict; breaches?: readonly SloBreach[]}) {
  const judgment = JUDGMENTS[slo];
  const badge = <Badge tone={judgment.tone}>{judgment.label}</Badge>;
  if (breaches.length === 0) return badge;
  return (
    <details class="slo-breaches" onClick={event => event.stopPropagation()} onKeyDown={event => event.stopPropagation()}>
      <summary aria-label="초과한 SLO 기준 보기">{badge}</summary>
      <ul>
        {breaches.map((row, index) => (
          <li key={`${row.line}:${index}`}>
            <strong>{Object.hasOwn(LINES, row.line) ? LINES[row.line] : safeText(row.line)}</strong>
            <div class="cell-sub">{measurements(row).join(' · ')}</div>
          </li>
        ))}
      </ul>
    </details>
  );
}
