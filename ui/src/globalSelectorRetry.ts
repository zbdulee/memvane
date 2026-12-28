const RETRY_LABELS: ReadonlyMap<string, string> = new Map([
  ['deferred_resource', '자원 부족으로 보류'],
  ['deferred_priority', '우선 작업 대기'],
  ['deferred_recovery', '상태 확인 대기'],
  ['retry_failed', '학습 실패 · 재시도 대기'],
]);

export function globalSelectorRetryLabel(status: string | undefined): string | undefined {
  return status === undefined ? undefined : RETRY_LABELS.get(status);
}

const BLOCKED_DETAILS: ReadonlyMap<string, string> = new Map([
  ['training_peak_above_approved_cap', '메모리 상한 초과'],
]);

export function globalSelectorBlockedDetail(reason: string | null | undefined): string | undefined {
  return typeof reason === 'string' ? BLOCKED_DETAILS.get(reason) : undefined;
}

export type GlobalSelectorJobView = {status: string; blockedReason?: string | null; resumeAt?: string | null};

/** A blocked job's label: '학습 중단', with the memory cap named when that stopped it. */
export function globalSelectorBlockedLabel(job: GlobalSelectorJobView | null | undefined): string | undefined {
  if (job?.status !== 'blocked') return undefined;
  const reason = globalSelectorBlockedDetail(job.blockedReason);
  return reason === undefined ? '학습 중단' : `학습 중단 · ${reason}`;
}

export type GlobalSelectorJobStatusView = {stopped: boolean; label: string; detail: string | null};

/**
 * What the current job shows instead of a scheduled wake. A blocked batch stays stopped until
 * its rearm whatever check the wake carries, with the rearm time when it has one; a retrying
 * job shows its retry. Undefined: the wake itself is the status.
 */
export function globalSelectorJobStatus(
  job: GlobalSelectorJobView | null | undefined,
  detail: string | null,
  clock: (iso: string) => string,
): GlobalSelectorJobStatusView | undefined {
  const stop = globalSelectorBlockedLabel(job);
  if (job && stop !== undefined) {
    return {stopped: true, label: stop, detail: job.resumeAt ? `${clock(job.resumeAt)} 재개 예정` : detail};
  }
  const retry = globalSelectorRetryLabel(job?.status);
  return retry === undefined ? undefined : {stopped: false, label: retry, detail};
}

/** A retry with no wake queued: the ledger holds its time, and the periodic check wakes it then. */
export function globalSelectorRetryDetail(
  retryAt: string | null | undefined,
  fallback: string | null,
  clock: (iso: string) => string,
): string | null {
  return retryAt ? `${clock(retryAt)} 재시도 예정` : fallback;
}
