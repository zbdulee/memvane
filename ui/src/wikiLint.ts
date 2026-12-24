import type {WikiLintState} from './api/types';

const INTERRUPTED = '점검 중단, 다음 작업 때 이어감';

/** The Overview line of a main checkout's last wiki lint; `null` where the lint is off. */
export function wikiLintText(lint: WikiLintState): string {
  if (lint === null) return '위키 점검 꺼짐';
  if ('unavailable' in lint) return '위키 점검 확인 불가';
  if (lint.missingRelated === null) return lint.interrupted ? INTERRUPTED : '위키 점검 전';
  const counts = [
    `대상 없는 related ${lint.missingRelated}`,
    `대상이 여럿인 related ${lint.ambiguousRelated}`,
    `식별자 중복 쌍 ${lint.duplicatePairs}`,
    `읽을 수 없는 카드 ${lint.unreadable}`,
  ];
  if (lint.interrupted) counts.push(INTERRUPTED);
  return counts.join(' · ');
}
