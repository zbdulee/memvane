import {useState} from 'preact/hooks';
import {applyOnboardingStep, previewOnboarding} from '../api/client';
import type {OnboardingPreviewResponse, OnboardingStepResult} from '../api/types';
import {safeText} from '../text';

interface Props {
  readOnly: boolean;
  onClose: () => void;
  onActivated: () => void;
}

type Stage = 'input' | 'reviewed' | 'building' | 'activated';

function OnboardingBody(props: {
  stage: Stage;
  projectPath: string;
  preview: OnboardingPreviewResponse | null;
  stepResult: OnboardingStepResult | null;
  busy: boolean;
  onPathChange: (val: string) => void;
}) {
  const {stage, preview, stepResult} = props;
  return (
    <>
      {stage === 'input' ? (
        <>
          <p class="card-sub">.memvane/settings.json이 준비된 프로젝트의 절대 경로를 입력하세요.</p>
          <input
            type="text"
            class="input-line mono"
            placeholder="/Users/.../project"
            value={props.projectPath}
            disabled={props.busy}
            onInput={event => props.onPathChange((event.currentTarget as HTMLInputElement).value)}
          />
        </>
      ) : null}
      {preview !== null && stage !== 'input' ? (
        <dl class="modal-kv">
          <dt class="muted">프로젝트</dt><dd class="mono">{safeText(preview.projectPath)}</dd>
          <dt class="muted">설치 ID</dt><dd class="mono">{safeText(preview.installId)}</dd>
          <dt class="muted">previewSha256</dt><dd class="mono">{preview.previewSha256.slice(0, 12)}…</dd>
        </dl>
      ) : null}
      {stepResult ? (
        <div class="action-feedback mono" role="status">
          상태: {safeText(stepResult.status)}{stepResult.phase ? ` (${safeText(stepResult.phase)})` : ''}
          {stepResult.reason ? ` · ${safeText(stepResult.reason)}` : ''}
        </div>
      ) : null}
      {stage === 'activated' && Array.isArray(stepResult?.gitignoreEntries) ? (
        <div>
          <div class="card-sub">.gitignore 추가 권장 항목:</div>
          <pre class="code-block">{stepResult.gitignoreEntries.join('\n')}</pre>
        </div>
      ) : null}
    </>
  );
}

function OnboardingFooter(props: {
  stage: Stage;
  busy: boolean;
  readOnly: boolean;
  hasPath: boolean;
  onClose: () => void;
  onPreview: () => void;
  onStep: (step: 'prepare' | 'status' | 'finalize' | 'activate') => void;
}) {
  return (
    <div class="modal-footer">
      <button type="button" class="btn btn-sm" disabled={props.busy} onClick={props.onClose}>닫기</button>
      {props.stage === 'input' ? (
        <button type="button" class="btn btn-sm btn-primary" disabled={props.busy || !props.hasPath} onClick={props.onPreview}>
          계획 미리보기
        </button>
      ) : null}
      {props.stage === 'reviewed' ? (
        <button type="button" class="btn btn-sm btn-primary" disabled={props.busy || props.readOnly} onClick={() => props.onStep('prepare')}>
          초기 빌드 등록
        </button>
      ) : null}
      {props.stage === 'building' ? (
        <>
          <button type="button" class="btn btn-sm" disabled={props.busy || props.readOnly} onClick={() => props.onStep('status')}>상태 확인</button>
          <button type="button" class="btn btn-sm" disabled={props.busy || props.readOnly} onClick={() => props.onStep('finalize')}>마무리</button>
          <button type="button" class="btn btn-sm btn-primary" disabled={props.busy || props.readOnly} onClick={() => props.onStep('activate')}>활성화</button>
        </>
      ) : null}
    </div>
  );
}

export function OnboardingWizardModal({readOnly, onClose, onActivated}: Props) {
  const [projectPath, setProjectPath] = useState('');
  const [preview, setPreview] = useState<OnboardingPreviewResponse | null>(null);
  const [stepResult, setStepResult] = useState<OnboardingStepResult | null>(null);
  const [stage, setStage] = useState<Stage>('input');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runPreview = () => {
    setBusy(true);
    setError(null);
    previewOnboarding(projectPath.trim()).then(
      res => { setPreview(res); setStage('reviewed'); setBusy(false); },
      err => { setError(err instanceof Error ? err.message : '온보딩 계획 조회에 실패했습니다.'); setBusy(false); },
    );
  };

  const runStep = (step: 'prepare' | 'status' | 'finalize' | 'activate') => {
    if (preview === null) return;
    setBusy(true);
    setError(null);
    applyOnboardingStep({
      step,
      projectPath: preview.projectPath,
      stateRoot: preview.stateRoot,
      installId: preview.installId,
      originSha256: preview.originSha256,
      providerSha256: preview.providerSha256,
      previewSha256: preview.previewSha256,
    }).then(
      res => {
        setStepResult(res);
        setBusy(false);
        if (step === 'prepare') setStage('building');
        if (step === 'activate' && res.status === 'selected') { setStage('activated'); onActivated(); }
      },
      err => { setError(err instanceof Error ? err.message : '단계 실행에 실패했습니다.'); setBusy(false); },
    );
  };

  return (
    <div class="modal-backdrop" role="presentation" onClick={e => e.target === e.currentTarget && !busy && onClose()}>
      <div class="modal-dialog" role="dialog" aria-modal="true" aria-label="프로젝트 온보딩">
        <h3 class="modal-title">새 프로젝트 온보딩</h3>
        <OnboardingBody
          stage={stage} projectPath={projectPath} preview={preview} stepResult={stepResult}
          busy={busy} onPathChange={setProjectPath}
        />
        {error ? <div class="inline-error">{safeText(error)}</div> : null}
        <OnboardingFooter
          stage={stage} busy={busy} readOnly={readOnly} hasPath={projectPath.trim() !== ''}
          onClose={onClose} onPreview={runPreview} onStep={runStep}
        />
      </div>
    </div>
  );
}
