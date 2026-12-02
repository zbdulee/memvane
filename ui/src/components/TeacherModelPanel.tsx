import {useEffect, useState} from 'preact/hooks';
import {ApiError, getTeacherModelSettings, setTeacherEffort, setTeacherModel} from '../api/client';
import type {TeacherEffort, TeacherModelHost, TeacherModelSettings} from '../api/types';
import {safeText} from '../text';

const HOSTS = [['claude', 'Claude'], ['codex', 'Codex']] as const;
const DEFAULT_EFFORTS: readonly TeacherEffort[] = ['low', 'medium', 'high', 'xhigh'];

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

  const saveEffort = async (host: TeacherModelHost, effort: TeacherEffort) => {
    setSaving(true);
    setNotice('');
    try {
      const result = await setTeacherEffort(host, effort);
      setSettings(current => current && {
        ...current,
        [host]: {...current[host], effort: result.effort, options: result.options},
      });
    } catch {
      setNotice('정답지 생성 effort를 저장할 수 없습니다.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <section class="card" aria-label="정답지 생성 모델 설정">
      <div class="card-header">
        <div>
          <div class="card-title">정답지 생성 모델 설정</div>
          <div class="card-sub">각 사례를 수집한 호스트에서 정답지를 생성합니다. 모델과 effort 선택은 모든 프로젝트에 적용됩니다.</div>
        </div>
      </div>
      {loadFailed
        ? <div class="setting-row">
          <span class="card-sub" role="status">정답지 생성 모델 설정을 불러올 수 없습니다.</span>
          <button type="button" class="btn btn-sm" onClick={retry}>다시 조회</button>
        </div>
        : settings === null && <div class="empty-note" role="status">설정을 불러오는 중…</div>}
      {settings !== null && (
        <div class="table-wrap">
          <table class="teacher-settings-table" aria-label="정답지 생성 모델 설정">
            <thead>
              <tr><th scope="col">호스트</th><th scope="col">정답지 모델</th><th scope="col">Effort</th></tr>
            </thead>
            <tbody>
              {HOSTS.map(([host, label]) => {
                const {model, options, effort, effortOptions} = settings[host];
                const unavailable = model !== null && !options.includes(model);
                const automatic = options[0] ? `기본 자동 선택 (${safeText(options[0])})` : '기본 자동 선택';
                const levels = effortOptions.length > 0 ? effortOptions : DEFAULT_EFFORTS;
                return (
                  <tr key={host}>
                    <th scope="row">{label}</th>
                    <td>
                      <div class="wiki-settings-control">
                        <select aria-label={`${label} 정답지 모델`} value={model ?? ''} disabled={saving}
                          onChange={event => void save(host, event.currentTarget.value || null)}>
                          <option value="">{automatic}</option>
                          {unavailable && <option value={model} disabled>{safeText(model)} (사용 불가)</option>}
                          {options.map(option => <option key={option} value={option}>{safeText(option)}</option>)}
                        </select>
                        {options.length === 0 && <span class="card-sub">지원되는 모델을 찾을 수 없습니다.</span>}
                      </div>
                    </td>
                    <td>
                      <select aria-label={`${label} 정답지 effort`} value={effort} disabled={saving}
                        onChange={event => void saveEffort(host, event.currentTarget.value as TeacherEffort)}>
                        {levels.map(level => <option key={level} value={level}>{level}</option>)}
                      </select>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {notice && <div class="empty-note" role="status">{notice}</div>}
    </section>
  );
}
