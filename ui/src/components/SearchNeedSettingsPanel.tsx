import {useEffect, useState} from 'preact/hooks';
import {getSearchNeedSettings, setSearchNeedMode} from '../api/client';
import type {SearchNeedGlobalMode, SearchNeedSettings} from '../api/types';

const MODE_OPTIONS: readonly [SearchNeedGlobalMode, string][] = [
  ['on', '켜짐 (기본)'],
  ['shadow', '관찰만 (shadow)'],
  ['off', '꺼짐'],
];

export function SearchNeedSettingsPanel() {
  const [settings, setSettings] = useState<SearchNeedSettings | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [errorNotice, setErrorNotice] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    void getSearchNeedSettings(controller.signal).then(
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

  const save = async (mode: SearchNeedGlobalMode) => {
    setSaving(true);
    setErrorNotice('');
    try {
      const updated = await setSearchNeedMode(mode);
      setSettings(updated);
    } catch {
      setErrorNotice('프롬프트 검색 게이트 설정을 저장할 수 없습니다.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <section class="card" aria-label="프롬프트 검색 게이트 설정">
      <div class="card-header">
        <div>
          <div class="card-title">프롬프트 검색 게이트</div>
          <div class="card-sub">
            짧은 맞장구·단순 지시에서 위키 검색을 생략합니다(카드 Selector보다 앞단에서 동작). 모든 프로젝트에 적용되는 사용자 설정입니다.
          </div>
        </div>
      </div>
      {loadFailed && (
        <div class="setting-row">
          <span class="card-sub" role="status">프롬프트 검색 게이트 설정을 불러올 수 없습니다.</span>
          <button type="button" class="btn btn-sm" onClick={retry}>다시 조회</button>
        </div>
      )}
      {!loadFailed && settings === null && <div class="empty-note" role="status">설정을 불러오는 중…</div>}
      {settings !== null && (
        <div class="setting-row">
          <label for="search-need-mode">동작 모드</label>
          <select id="search-need-mode" value={settings.mode} disabled={saving}
            onChange={event => void save(event.currentTarget.value as SearchNeedGlobalMode)}>
            {MODE_OPTIONS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </div>
      )}
      {settings !== null && settings.envOverride !== null && (
        <div class="empty-note" role="status">
          환경 변수 MEMVANE_SEARCH_NEED={settings.envOverride}이 우선 적용 중입니다.
        </div>
      )}
      {errorNotice && <div class="empty-note" role="status">{errorNotice}</div>}
    </section>
  );
}
