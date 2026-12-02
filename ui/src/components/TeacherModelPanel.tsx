import {useEffect, useState} from 'preact/hooks';
import {ApiError, getTeacherModelSettings, setTeacherModel} from '../api/client';
import type {TeacherModelHost, TeacherModelSettings} from '../api/types';
import {safeText} from '../text';

const HOSTS = [['claude', 'Claude'], ['codex', 'Codex']] as const;

export function TeacherModelPanel() {
  const [settings, setSettings] = useState<TeacherModelSettings | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    void getTeacherModelSettings(controller.signal).then(
      result => {
        if (!controller.signal.aborted) setSettings(result);
      },
      () => {
        if (!controller.signal.aborted) setLoadFailed(true);
      },
    );
    return () => controller.abort();
  }, [attempt]);

  const retry = () => {
    setLoadFailed(false);
    setAttempt(value => value + 1);
  };

  const save = async (host: TeacherModelHost, model: string | null) => {
    setSaving(true);
    setNotice('');
    try {
      const result = await setTeacherModel(host, model);
      setSettings(current => current && {...current, [host]: {...current[host], model: result.model}});
    } catch (error) {
      if (error instanceof ApiError && error.code === 'teacher_model_unavailable') {
        setNotice('모델을 사용할 수 없어 목록을 다시 조회합니다.');
        retry();
      } else {
        setNotice('정답지 생성 모델을 저장할 수 없습니다.');
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <section class="card" aria-label="정답지 생성 모델 설정">
      <div class="card-header">
        <div>
          <div class="card-title">정답지 생성 모델 설정</div>
          <div class="card-sub">각 사례를 수집한 호스트에서 정답지를 생성합니다. 모델 선택은 모든 프로젝트에 적용됩니다.</div>
        </div>
      </div>
      {loadFailed
        ? <div class="setting-row">
          <span class="card-sub" role="status">정답지 생성 모델 설정을 불러올 수 없습니다.</span>
          <button type="button" class="btn btn-sm" onClick={retry}>다시 조회</button>
        </div>
        : settings === null && <div class="empty-note" role="status">설정을 불러오는 중…</div>}
      {settings !== null && (
        <div class="teacher-grid">
          {HOSTS.map(([host, label]) => {
            const {model, options} = settings[host];
            const unavailable = model !== null && !options.includes(model);
            const automatic = options[0] ? `기본 자동 선택 (${safeText(options[0])})` : '기본 자동 선택';
            const selectId = `teacher-model-${host}`;
            return (
              <>
                <label for={selectId}>{label} 정답지 모델</label>
                <select id={selectId} value={model ?? ''} disabled={saving}
                  onChange={event => void save(host, event.currentTarget.value || null)}>
                  <option value="">{automatic}</option>
                  {unavailable && <option value={model} disabled>{safeText(model)} (사용 불가)</option>}
                  {options.map(option => <option key={option} value={option}>{safeText(option)}</option>)}
                </select>
                {options.length === 0
                  ? <span class="card-sub">지원되는 모델을 찾을 수 없습니다.</span>
                  : <span />}
              </>
            );
          })}
        </div>
      )}
      {notice && <div class="empty-note" role="status">{notice}</div>}
    </section>
  );
}
