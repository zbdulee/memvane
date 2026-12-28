import {useState} from 'preact/hooks';
import {
  applyLearningRollback,
  applyLearningTeacher,
  previewLearningRollback,
  previewLearningTeacher,
} from '../api/client';
import type {InstallId, RollbackActionPreview, TeacherActionPreview} from '../api/types';
import {safeText} from '../text';
import {ActionConfirmModal} from './ActionConfirmModal';

interface Props {
  installId: InstallId;
  teacherEnabled: boolean;
  readOnly: boolean;
  allowRollback?: boolean;
  plainTeacherLabel?: boolean;
  onApplied: () => void;
}

function teacherCopy(plain: boolean) {
  if (plain) {
    return {
      on: '정답 판정(Teacher) 켜기',
      off: '정답 판정(Teacher) 끄기',
      modalOn: '정답 판정(Teacher) 켜기',
      modalOff: '정답 판정(Teacher) 끄기',
      description: '이 설치의 기본 학습 공간에서 정답 판정(Teacher)을 켜거나 끕니다. 로컬 학습과 recall은 계속 동작합니다.',
      noticeOn: '정답 판정(Teacher)이 켜졌습니다.',
      noticeOff: '정답 판정(Teacher)이 꺼졌습니다.',
    };
  }
  return {
    on: 'Teacher 켜기',
    off: 'Teacher 끄기',
    modalOn: 'Teacher 라벨링 켜기',
    modalOff: 'Teacher 라벨링 끄기',
    description: '이 설치의 기본 학습 공간에서 Teacher를 켜거나 끕니다. 로컬 학습과 recall은 계속 동작합니다.',
    noticeOn: 'Teacher가 켜졌습니다.',
    noticeOff: 'Teacher가 꺼졌습니다.',
  };
}

function TeacherModal(props: {
  preview: TeacherActionPreview | null;
  plain: boolean;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const {preview} = props;
  if (preview === null) return null;
  const copy = teacherCopy(props.plain);
  return (
    <ActionConfirmModal
      title={preview.targetEnabled ? copy.modalOn : copy.modalOff}
      description={copy.description}
      items={[
        {label: '현재 상태', value: preview.currentEnabled ? '켜짐' : '꺼짐'},
        {label: '변경 후', value: preview.targetEnabled ? '켜짐' : '꺼짐'},
      ]}
      previewSha256={preview.previewSha256}
      confirmLabel={preview.targetEnabled ? copy.on : copy.off}
      busy={props.busy}
      error={props.error}
      onConfirm={props.onConfirm}
      onCancel={props.onCancel}
    />
  );
}

function RollbackModal(props: {
  preview: RollbackActionPreview | null;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const {preview} = props;
  if (preview === null) return null;
  const status = String(preview.plan.status ?? 'unknown');
  const canRollback = status === 'rollback_planned';
  return (
    <ActionConfirmModal
      title="직전 Selector 모델로 되돌리기"
      description={canRollback ? '가장 최근에 적용한 모델 교체를 되돌리고 직전 모델을 다시 사용합니다.' : `되돌릴 수 있는 적용 이력이 없습니다 (${status}).`}
      items={[{label: '계획 상태', value: status}]}
      previewSha256={preview.previewSha256}
      confirmLabel={canRollback ? '되돌리기' : '닫기'}
      danger={canRollback}
      busy={props.busy}
      error={props.error}
      onConfirm={() => (canRollback ? props.onConfirm() : props.onCancel())}
      onCancel={props.onCancel}
    />
  );
}

export function LearningActionsPanel({
  installId,
  teacherEnabled,
  readOnly,
  allowRollback = true,
  plainTeacherLabel = false,
  onApplied,
}: Props) {
  const copy = teacherCopy(plainTeacherLabel);
  const [teacherPreview, setTeacherPreview] = useState<TeacherActionPreview | null>(null);
  const [rollbackPreview, setRollbackPreview] = useState<RollbackActionPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const openTeacher = () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    previewLearningTeacher(installId, !teacherEnabled).then(
      res => { setBusy(false); setTeacherPreview(res); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : 'Teacher 미리보기를 불러오지 못했습니다.'); },
    );
  };

  const confirmTeacher = () => {
    if (teacherPreview === null) return;
    setBusy(true);
    setError(null);
    applyLearningTeacher(installId, teacherPreview.targetEnabled, teacherPreview.previewSha256).then(
      () => {
        setBusy(false);
        setTeacherPreview(null);
        setNotice(teacherPreview.targetEnabled ? copy.noticeOn : copy.noticeOff);
        onApplied();
      },
      err => { setBusy(false); setError(err instanceof Error ? err.message : 'Teacher 설정을 바꾸지 못했습니다.'); },
    );
  };

  const openRollback = () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    previewLearningRollback(installId).then(
      res => { setBusy(false); setRollbackPreview(res); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '되돌리기 계획을 불러오지 못했습니다.'); },
    );
  };

  const confirmRollback = () => {
    if (rollbackPreview === null) return;
    setBusy(true);
    setError(null);
    applyLearningRollback(installId, rollbackPreview.previewSha256).then(
      () => { setBusy(false); setRollbackPreview(null); setNotice('직전 Selector 모델로 되돌렸습니다.'); onApplied(); },
      err => { setBusy(false); setError(err instanceof Error ? err.message : '직전 모델로 되돌리지 못했습니다.'); },
    );
  };

  return (
    <>
      <div class="action-row" aria-label="학습 제어">
        <button type="button" class="btn btn-sm" disabled={readOnly || busy} onClick={openTeacher}>
          {teacherEnabled ? copy.off : copy.on}
        </button>
        {allowRollback ? (
          <button type="button" class="btn btn-sm btn-danger" disabled={readOnly || busy} onClick={openRollback}>
            직전 모델로 되돌리기
          </button>
        ) : null}
      </div>
      {notice ? <div class="action-feedback" role="status">{safeText(notice)}</div> : null}
      {error ? <div class="inline-error">{safeText(error)}</div> : null}
      <TeacherModal preview={teacherPreview} plain={plainTeacherLabel} busy={busy} error={error} onConfirm={confirmTeacher} onCancel={() => !busy && setTeacherPreview(null)} />
      <RollbackModal preview={rollbackPreview} busy={busy} error={error} onConfirm={confirmRollback} onCancel={() => !busy && setRollbackPreview(null)} />
    </>
  );
}
