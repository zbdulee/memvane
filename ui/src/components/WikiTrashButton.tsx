import {useState} from 'preact/hooks';
import {applyWikiTrash, previewWikiTrash, refreshWikiTrashInventory} from '../api/client';
import type {WikiTrashApplyResponse, WikiTrashPreview, WikiTrashProjectRow} from '../api/types';
import {formatBytes} from '../pages/RuntimePage';
import {formatCount, safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

const REASONS: Record<string, string> = {
  pending_retire_intents: '카드 보관·삭제 작업이 끝나지 않아 건너뜀',
  ledger_untrusted: '카드 삭제 기록을 읽을 수 없어 건너뜀',
  inventory_refresh_required: '호스트 설치 목록 확인 필요',
  host_inventory_unavailable: '호스트 설치 목록을 확인하지 못함 (다시 확인 가능)',
  wiki_host_inventory_unavailable: '호스트 설치 목록을 판정할 수 없음',
  wiki_older_host_installed: '휴지통 기능이 없는 이전 버전 호스트가 설치되어 있음 (호스트 업데이트 필요)',
  wiki_hosts_changed: '확인 중 호스트 설치가 바뀜',
  wiki_root_unsafe: '위키 경로를 확인할 수 없음',
  preview_budget: '이번 미리보기 한도 안에 확인하지 못함 (다음 실행 때 확인)',
  preview_failed: '프로젝트를 읽지 못해 건너뜀',
};

function rowLine(row: WikiTrashProjectRow): string {
  const counts = `카드 ${formatCount(row.cards)} · 보관본 ${formatCount(row.archives)}`;
  const rest = row.remaining > 0 ? ` · 다음 실행 ${formatCount(row.remaining)}` : '';
  if (row.state === 'ready') return `${row.name}: ${counts}${rest}`;
  const why = REASONS[row.reason ?? ''] ?? row.reason ?? row.state;
  const sealed = row.cards + row.archives > 0 ? ` · ${counts}` : '';
  return `${row.name}: ${why}${row.detail ? ` (${row.detail})` : ''}${sealed}${rest}`;
}

function summary(preview: WikiTrashPreview): string[] {
  return preview.projects.filter(row => row.state !== 'empty').map(rowLine);
}

function appliedNotice(res: WikiTrashApplyResponse): string {
  const kept = res.skippedChanged + res.skippedFiles;
  const keptText = kept > 0 ? ` 바뀌었거나 건너뛴 ${formatCount(kept)}개는 그대로 둡니다.` : '';
  const leftText = res.status === 'partial' ? ' 남은 항목은 다시 실행하면 이어서 비웁니다.' : '';
  return `카드 ${formatCount(res.deletedCards)}개, 보관본 ${formatCount(res.deletedArchives)}개를 지웠습니다.${keptText}${leftText}`;
}

function confirmItems(preview: WikiTrashPreview) {
  const items = [
    {label: '폐기 카드', value: `${formatCount(preview.totals.cards)}개`},
    {label: '삭제 보관본', value: `${formatCount(preview.totals.archives)}개`},
    {label: '용량', value: formatBytes(preview.totals.bytes)},
  ];
  if (preview.totals.remaining > 0) {
    items.push({label: '이번에 못 담은 항목', value: `${formatCount(preview.totals.remaining)}개 (다음 실행)`});
  }
  return items;
}

type NextStep = 'apply' | 'refresh' | 'close';

function canRefresh(preview: WikiTrashPreview): boolean {
  return preview.needsInventoryRefresh && !preview.refreshRunning;
}

function nextStep(preview: WikiTrashPreview): NextStep {
  if (preview.previewSha256 !== null && preview.totals.cards + preview.totals.archives > 0) return 'apply';
  return canRefresh(preview) ? 'refresh' : 'close';
}

const STEP_LABELS: Record<NextStep, string> = {
  apply: '비우기 실행',
  refresh: '호스트 설치 목록 다시 확인',
  close: '변경 없음 (닫기)',
};

function TrashModal(props: {
  preview: WikiTrashPreview;
  busy: boolean;
  error: string | null;
  onStep: (step: NextStep) => void;
  onCancel: () => void;
}) {
  const step = nextStep(props.preview);
  // Another project's approvable trash never hides the inventory retry of the ones that need it.
  const refreshToo = step === 'apply' && canRefresh(props.preview);
  return (
    <ActionConfirmModal
      title="위키 휴지통 비우기 확인"
      description="폐기된(discarded) 카드와 카드를 삭제할 때 남긴 보관본(retired-wiki)을 지웁니다. 미리보기 뒤에 바뀐 파일은 지우지 않습니다."
      items={confirmItems(props.preview)}
      listTitle="프로젝트별"
      list={summary(props.preview)}
      previewSha256={props.preview.previewSha256}
      warning={props.preview.refreshRunning ? '호스트 설치 목록을 확인하는 중입니다.' : null}
      confirmLabel={STEP_LABELS[step]}
      danger={step === 'apply'}
      secondaryLabel={refreshToo ? STEP_LABELS.refresh : null}
      onSecondary={() => props.onStep('refresh')}
      busy={props.busy}
      error={props.error}
      onConfirm={() => props.onStep(step)}
      onCancel={props.onCancel}
    />
  );
}

function useWikiTrash(onEmptied: () => void) {
  const [preview, setPreview] = useState<WikiTrashPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const start = (task: Promise<void>, fallback: string) => {
    setBusy(true);
    setError(null);
    task.then(() => setBusy(false), (err: unknown) => {
      setBusy(false);
      setError(err instanceof Error ? err.message : fallback);
    });
  };
  const open = () => {
    setNotice(null);
    start(previewWikiTrash().then(setPreview), '휴지통 미리보기에 실패했습니다.');
  };
  const step = (next: NextStep) => {
    if (preview === null || next === 'close') {
      setPreview(null);
    } else if (next === 'refresh') {
      start(refreshWikiTrashInventory().then(() => {
        setPreview(null);
        setNotice('호스트 설치 목록을 확인하는 중입니다. 끝나면 휴지통 비우기를 다시 눌러 주세요.');
      }), '호스트 설치 목록 확인을 시작하지 못했습니다.');
    } else if (preview.previewSha256 !== null) {
      start(applyWikiTrash(preview.previewSha256).then(res => {
        setPreview(null);
        setNotice(appliedNotice(res));
        onEmptied();
      }), '휴지통 비우기에 실패했습니다.');
    }
  };
  const cancel = () => { if (!busy) setPreview(null); };
  return {preview, busy, notice, error, open, step, cancel};
}

export function WikiTrashButton(props: {allProjects: boolean; readOnly: boolean; onEmptied: () => void}) {
  const trash = useWikiTrash(props.onEmptied);
  if (!props.allProjects || props.readOnly) return null;
  return (
    <>
      <button type="button" class="btn btn-sm" disabled={trash.busy} onClick={trash.open}>휴지통 비우기</button>
      {trash.notice ? <span class="action-feedback" role="status">{safeText(trash.notice)}</span> : null}
      {trash.error && trash.preview === null ? <span class="inline-error">{safeText(trash.error)}</span> : null}
      {trash.preview !== null ? (
        <TrashModal preview={trash.preview} busy={trash.busy} error={trash.error} onStep={trash.step} onCancel={trash.cancel} />
      ) : null}
    </>
  );
}
