import type {WikiLintState} from './api/types';

const INTERRUPTED = '점검 중단, 다음 작업 때 이어감';

/**
 * The Overview line of a main checkout's last wiki lint and the findings behind it.
 * The four counts are links, pairs and cards, so the line says how many kinds were found
 * and never adds the counts up. An interrupted lint shows on the line: its counts are
 * those of the lint before it.
 */
export function wikiLintText(lint: WikiLintState): {summary: string; items: string[]} {
  if (lint === null) return {summary: '위키 점검 꺼짐', items: []};
  if ('unavailable' in lint) return {summary: '위키 점검 확인 불가', items: []};
  if (lint.missingRelated === null) return {summary: lint.interrupted ? INTERRUPTED : '위키 점검 전', items: []};
  const counts: [string, number | null][] = [
    ['대상 없는 related', lint.missingRelated],
    ['대상이 여럿인 related', lint.ambiguousRelated],
    ['식별자 중복 쌍', lint.duplicatePairs],
    ['읽을 수 없는 카드', lint.unreadable],
  ];
  const kinds = counts.filter(([, count]) => count !== 0).length;
  const items = counts.map(([label, count]) => `${label} ${count}`);
  if (lint.interrupted) items.push(INTERRUPTED);
  const found = kinds === 0 ? '위키 점검 문제 없음' : `위키 점검 문제 ${kinds}종류`;
  return {summary: lint.interrupted ? `${found} · 점검 중단` : found, items};
}
