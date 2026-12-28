import {useEffect, useState} from 'preact/hooks';
import {applyProjectSettings, getProjectSettings, previewProjectSettings} from '../api/client';
import type {ProjectSettingsPreview, ProjectSettingsState, TargetId} from '../api/types';
import {formatCount, safeText} from '../text';

function VisibilityPreview({preview}: {preview: ProjectSettingsPreview}) {
  const capacity = preview.wikiCapacity;
  return <div class="card-sub" role="status">
    <p>숨김 {formatCount(preview.hiddenCardsTotal)}장 · 다시 표시 {formatCount(preview.unhiddenCardsTotal)}장
      {' '}({formatCount(preview.unhiddenCardsBytes ?? 0)}바이트)</p>
    {preview.changes.skipPathsOrderChanged && <p>패턴 순서가 바뀝니다.</p>}
    {capacity && <p>게시 {formatCount(capacity.members)}장, {formatCount(capacity.bytes)}바이트
      {' '}· 용량 보류 {formatCount(capacity.unselectedMembers)}장, {formatCount(capacity.unselectedBytes)}바이트</p>}
    {preview.visibilityCountsTruncated && <p>읽기 한도에 도달해 일부 카드만 확인했습니다. 위 집계에는 확인한 카드만 들어 있습니다.</p>}
  </div>;
}

interface SettingsProps {
  targetId: TargetId; readOnly: boolean; refreshToken: number; onApplied?: (() => void) | undefined;
  /** Unsaved patterns, held by the page: opening a card unmounts this form. */
  draft: string | undefined;
  onDraft: (lines: string | undefined) => void;
}

export function ProjectSkipPaths({worktree, ...props}: SettingsProps & {worktree: boolean}) {
  return worktree ? null : <MainSkipPaths {...props} />;
}

function useProjectSkipPaths({targetId, readOnly, refreshToken, onApplied, draft, onDraft}: SettingsProps) {
  const [settings, setSettings] = useState<ProjectSettingsState | null>(null);
  const [preview, setPreview] = useState<{data: ProjectSettingsPreview; skipPaths: string[]} | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let current = true;
    void getProjectSettings(targetId).then(state => {
      if (current) setSettings(state);
    }, () => {
      if (current) setError('프로젝트 경로 제외 설정을 읽지 못했습니다.');
    });
    return () => { current = false; };
  }, [targetId, refreshToken]);

  const lines = draft ?? (settings === null ? '' : settings.settings.skipPaths.join('\n'));
  const editable = Boolean(settings?.editable) && !readOnly;

  async function submit() {
    setBusy(true);
    setError('');
    try {
      if (preview === null) {
        const skipPaths = draft === undefined ? (settings?.settings.skipPaths ?? []) : (draft ? draft.split('\n') : []);
        const data = await previewProjectSettings(targetId, {skipPaths});
        setPreview({data, skipPaths});
      } else {
        const result = await applyProjectSettings(targetId, preview.data.previewSha256, {skipPaths: preview.skipPaths});
        setPreview(null);
        if (result.status === 'applied') {
          setSettings(await getProjectSettings(targetId));
          onDraft(undefined);
          onApplied?.();
        } else {
          setError('설정이 달라졌습니다. 미리보기를 다시 확인하세요.');
        }
      }
    } catch {
      setError('경로 제외 설정을 처리하지 못했습니다. 패턴을 확인하세요.');
    } finally {
      setBusy(false);
    }
  }

  function edit(lines: string) {
    onDraft(lines);
    setPreview(null);
  }

  return {settings, lines, editable, busy, error, preview: preview?.data ?? null, edit, submit};
}

type Discovery = NonNullable<ProjectSettingsState['wikiDiscovery']>;

function DiscoveryCounts({discovery}: {discovery: Discovery}) {
  return <>
    {discovery.rediscoveredRevisions != null && ` · 다시 훑은 원문 ${formatCount(discovery.rediscoveredRevisions)}건`}
    {discovery.receiptHits != null && ` · 유료 호출 없이 처리 ${formatCount(discovery.receiptHits + (discovery.workerFreeKeys ?? 0))}건`}
    {discovery.pendingRevisions != null && ` · 처리 대기 ${formatCount(discovery.pendingRevisions)}건`}
  </>;
}

function DiscoveryStatus({discovery}: {discovery: Discovery}) {
  const reason = discovery.cursorReason ?? discovery.reason;
  return <p role="status">
    최근 동기화 · {safeText(discovery.mode ?? discovery.state)}
    <DiscoveryCounts discovery={discovery} />
    {discovery.cursorWrite && ` · 진행 위치 저장 ${safeText(discovery.cursorWrite)}`}
    {discovery.cursorArchive && ` · 손상된 진행 위치 파일 보관 ${safeText(discovery.cursorArchive)}`}
    {reason && ` · ${safeText(reason)}`}
  </p>;
}

function SkipPathsStatus({settings}: {settings: ProjectSettingsState | null}) {
  if (!settings) return null;
  return <>
    {settings.wikiDiscovery && <DiscoveryStatus discovery={settings.wikiDiscovery} />}
    {settings.skipPathIssues?.map(issue => <p key={issue.line}>
      {issue.line}행 · {safeText(issue.reason)}{issue.scope === null ? '' : ` · ${safeText(issue.scope)}`}
    </p>)}
  </>;
}

function MainSkipPaths(props: SettingsProps) {
  const {settings, lines, editable, busy, error, preview, edit, submit} = useProjectSkipPaths(props);
  const uncertain = settings?.skipPathsUncertain ?? 0;
  const [startOpen] = useState(props.draft !== undefined);
  return <details class="card-sub" open={startOpen}>
    <summary>원문 경로 제외{uncertain > 0 ? ` · 확인이 필요한 항목 ${formatCount(uncertain)}건` : ''}</summary>
    {error && <p class="inline-error" role="alert">{error}</p>}
    <SkipPathsStatus settings={settings} />
    {settings && <>
      <textarea class="textarea-code" aria-label="원문 제외 패턴" rows={4} value={lines} disabled={!editable || busy}
        onInput={event => edit(event.currentTarget.value)} />
      {editable && <button class="btn btn-sm" type="button" disabled={busy} onClick={() => void submit()}>
        {preview === null ? '영향 미리보기' : '설정 저장'}
      </button>}
    </>}
    {preview && <VisibilityPreview preview={preview} />}
  </details>;
}
