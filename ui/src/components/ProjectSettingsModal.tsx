import {useEffect, useState} from 'preact/hooks';
import {applyProjectSettings, getProjectSettings, previewProjectSettings} from '../api/client';
import type {ProjectSettingsPreview, ProjectSettingsState, TargetId} from '../api/types';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

interface Props {
  targetId: TargetId;
  readOnly: boolean;
  onClose: () => void;
  onSaved: () => void;
}

function parseLines(raw: string): string[] {
  return raw.split(/\r?\n/).map(line => line.trim()).filter(line => line !== '');
}

function previewCardsList(preview: ProjectSettingsPreview): string[] {
  const cards = [
    ...preview.hiddenCards.map(rel => `숨김: ${rel}`),
    ...preview.unhiddenCards.map(rel => `복원: ${rel}`),
  ];
  return cards.length > 0 ? cards : ['카드 표시 범위 변경 없음'];
}

function SettingsFormBody(props: {
  state: ProjectSettingsState | null;
  skipText: string;
  diagnostics: boolean;
  busy: boolean;
  error: string | null;
  onSkipChange: (value: string) => void;
  onDiagChange: (value: boolean) => void;
}) {
  const {state} = props;
  if (state === null) {
    return props.error === null ? <div class="empty-note">설정을 불러오는 중…</div> : null;
  }
  if (!state.editable) {
    return <div class="pill pill-warn">비-minimal 레거시 설정 파일은 대시보드 편집을 지원하지 않습니다.</div>;
  }
  return (
    <>
      <div class="card-sub">프로젝트 이름(읽기 전용): <strong class="mono">{safeText(state.settings.name)}</strong></div>
      <label class="card-sub" for="project-skip-paths">제외 경로 (skipPaths, 한 줄에 하나)</label>
      <textarea
        id="project-skip-paths"
        class="textarea-code"
        value={props.skipText}
        disabled={props.busy}
        onInput={event => props.onSkipChange((event.currentTarget as HTMLTextAreaElement).value)}
      />
      <label class="setting-row">
        <input
          type="checkbox"
          checked={props.diagnostics}
          disabled={props.busy}
          onChange={event => props.onDiagChange((event.currentTarget as HTMLInputElement).checked)}
        />{' '}
        진단 이벤트(diagnostics) 허용
      </label>
    </>
  );
}

function SettingsPreviewConfirm(props: {
  preview: ProjectSettingsPreview;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const {preview} = props;
  return (
    <ActionConfirmModal
      title="프로젝트 설정 적용 확인"
      description="아래 변경 사항을 .memvane/settings.json에 저장합니다. name 및 학습 프로필 블록은 그대로 유지됩니다."
      items={[
        {label: '추가 skipPaths', value: String(preview.changes.skipPathsAdded.length)},
        {label: '제거 skipPaths', value: String(preview.changes.skipPathsRemoved.length)},
        {label: '숨겨질 카드', value: String(preview.hiddenCardsTotal)},
        {label: '복원될 카드', value: String(preview.unhiddenCardsTotal)},
      ]}
      listTitle="영향 받는 위키 카드 (샘플)"
      list={previewCardsList(preview)}
      previewSha256={preview.previewSha256}
      confirmLabel="설정 저장"
      busy={props.busy}
      error={props.error}
      onConfirm={props.onConfirm}
      onCancel={props.onCancel}
    />
  );
}

export function ProjectSettingsModal({targetId, readOnly, onClose, onSaved}: Props) {
  const [state, setState] = useState<ProjectSettingsState | null>(null);
  const [skipText, setSkipText] = useState('');
  const [diagnostics, setDiagnostics] = useState(false);
  const [preview, setPreview] = useState<ProjectSettingsPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setError(null);
    getProjectSettings(targetId).then(
      loaded => {
        if (!alive) return;
        setState(loaded);
        setSkipText(loaded.settings.skipPaths.join('\n'));
        setDiagnostics(loaded.settings.diagnostics === true);
      },
      err => alive && setError(err instanceof Error ? err.message : '설정을 불러오지 못했습니다.'),
    );
    return () => { alive = false; };
  }, [targetId]);

  const proposed = () => ({skipPaths: parseLines(skipText), diagnostics});
  const runPreview = () => {
    setBusy(true);
    setError(null);
    previewProjectSettings(targetId, proposed()).then(
      result => { setPreview(result); setBusy(false); },
      err => { setError(err instanceof Error ? err.message : '미리보기에 실패했습니다.'); setBusy(false); },
    );
  };
  const confirmApply = () => {
    if (preview === null) return;
    setBusy(true);
    setError(null);
    applyProjectSettings(targetId, preview.previewSha256, proposed()).then(
      () => { setBusy(false); onSaved(); onClose(); },
      err => { setError(err instanceof Error ? err.message : '적용에 실패했습니다.'); setBusy(false); },
    );
  };

  if (preview !== null) {
    return (
      <SettingsPreviewConfirm
        preview={preview}
        busy={busy}
        error={error}
        onConfirm={confirmApply}
        onCancel={() => !busy && setPreview(null)}
      />
    );
  }

  return (
    <div class="modal-backdrop" role="presentation" onClick={e => e.target === e.currentTarget && !busy && onClose()}>
      <div class="modal-dialog" role="dialog" aria-modal="true" aria-label="프로젝트 설정 편집">
        <h3 class="modal-title">프로젝트 설정 (.memvane/settings.json)</h3>
        <SettingsFormBody
          state={state} skipText={skipText} diagnostics={diagnostics} busy={busy} error={error}
          onSkipChange={setSkipText} onDiagChange={setDiagnostics}
        />
        {error ? <div class="inline-error">{safeText(error)}</div> : null}
        <div class="modal-footer">
          <button type="button" class="btn btn-sm" disabled={busy} onClick={onClose}>닫기</button>
          {state?.editable ? (
            <button type="button" class="btn btn-sm btn-primary" disabled={busy || readOnly} onClick={runPreview}>
              {busy ? '계산 중…' : '미리보기'}
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
