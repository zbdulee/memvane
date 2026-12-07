import type {AlertBannerItem, AlertSeverity} from './api/types';

const SEVERITY_RANK: Record<AlertSeverity, number> = {info: 0, warn: 1, error: 2};

/** Codes whose server message is the whole notice (names, counts, cause and effect): shown as is. */
export const SERVER_WORDED: ReadonlySet<string> = new Set([
  'view_preparing', 'view_preparing_unchecked', 'view_check_partial', 'laya_vector_resource_deferred',
  'wiki_store_capacity_near', 'prune_clock_ahead',
]);

export interface AlertGroup {
  key: string;
  code: string;
  severity: AlertSeverity;
  items: AlertBannerItem[];
}

/** The full scope identity: kind and the whole id (a target id starts with its install's id). */
export function scopeKey(alert: AlertBannerItem): string {
  switch (alert.scope.kind) {
    case 'global':
      return 'global';
    case 'install':
      return `install:${alert.scope.installId}`;
    case 'target':
      return `target:${alert.scope.targetId}`;
  }
}

/** A short scope label for display only. */
export function scopeText(alert: AlertBannerItem): string {
  switch (alert.scope.kind) {
    case 'global':
      return '전체';
    case 'install':
      return alert.scope.installId.slice(0, 8);
    case 'target':
      return alert.scope.targetId.slice(0, 8);
  }
}

/** Server-worded notices stay one row per scope, each with its own path, count and severity. */
function groupKey(alert: AlertBannerItem): string {
  return SERVER_WORDED.has(alert.code) ? `${alert.code}@${scopeKey(alert)}` : alert.code;
}

export function groupAlerts(alerts: readonly AlertBannerItem[]): AlertGroup[] {
  const groups = new Map<string, AlertGroup>();
  for (const alert of alerts) {
    const key = groupKey(alert);
    const group = groups.get(key);
    if (group === undefined) {
      groups.set(key, {key, code: alert.code, severity: alert.severity, items: [alert]});
    } else {
      group.items.push(alert);
      if (SEVERITY_RANK[alert.severity] > SEVERITY_RANK[group.severity]) group.severity = alert.severity;
    }
  }
  return [...groups.values()];
}
