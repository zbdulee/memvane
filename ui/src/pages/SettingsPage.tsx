import {useEffect, useState} from 'preact/hooks';
import {
  getWikiExtractorModels, getWikiExtractorSettings, setWikiExtractorCli, setWikiExtractorModel,
} from '../api/client';
import type {WikiExtractorCli, WikiExtractorModelCatalog, WikiExtractorSettings} from '../api/types';
import {safeText} from '../text';

const EXTRACTOR_CLI_NAMES = {claude: 'Claude', codex: 'Codex', hermes: 'Hermes'} as const;

interface WikiExtractorModelSelectProps {
  cli: WikiExtractorCli;
  model: string | null;
  defaultModel: string | null;
  disabled: boolean;
  onChange: (model: string | null) => void;
}

function WikiExtractorModelSelect({cli, model, defaultModel, disabled, onChange}: WikiExtractorModelSelectProps) {
  const [catalog, setCatalog] = useState<WikiExtractorModelCatalog | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void getWikiExtractorModels(cli, controller.signal).then(
      result => {
        if (!controller.signal.aborted) setCatalog(result);
      },
      () => {
        if (!controller.signal.aborted) setCatalog({models: [], status: 'unavailable'});
      },
    );
    return () => controller.abort();
  }, [cli, attempt]);

  const models = new Map(catalog?.models.map(({id, label}) => [id, label]));
  if (model !== null && !models.has(model)) models.set(model, model);
  const defaultLabel = defaultModel === null
    ? `${EXTRACTOR_CLI_NAMES[cli]} 기본 모델`
    : `기본값 (${safeText(defaultModel)})`;
  const retry = () => {
    setCatalog(null);
    setAttempt(value => value + 1);
  };

  return (
    <div class="setting-row">
      <label>{EXTRACTOR_CLI_NAMES[cli]} 모델
        <select value={model ?? ''} disabled={disabled}
          onChange={event => onChange(event.currentTarget.value || null)}>
          <option value="">{defaultLabel}</option>
          {Array.from(models, ([id, label]) => <option key={id} value={id}>{safeText(label || id)}</option>)}
        </select>
      </label>
      {catalog === null && <span class="card-sub" role="status">모델 목록 조회 중…</span>}
      {catalog?.status === 'unavailable' && <>
        <span class="card-sub" role="status">모델 목록을 불러올 수 없습니다.</span>
        <button class="btn btn-sm" type="button" onClick={retry}>다시 조회</button>
      </>}
    </div>
  );
}

type SettingsLoadState =
  | {status: 'loading'}
  | {status: 'failed'}
  | {status: 'ready'; settings: WikiExtractorSettings};

type SettingsChange = {cli: WikiExtractorSettings['cli']} | {cli: WikiExtractorCli; model: string | null};

export function SettingsPage() {
  const [load, setLoad] = useState<SettingsLoadState>({status: 'loading'});
  const [attempt, setAttempt] = useState(0);
  const [notice, setNotice] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void getWikiExtractorSettings(controller.signal).then(
      settings => {
        if (!controller.signal.aborted) setLoad({status: 'ready', settings});
      },
      () => {
        if (!controller.signal.aborted) setLoad({status: 'failed'});
      },
    );
    return () => controller.abort();
  }, [attempt]);

  const retry = () => {
    setLoad({status: 'loading'});
    setAttempt(value => value + 1);
  };
  const save = async (change: SettingsChange) => {
    setSaving(true);
    setNotice('');
    try {
      const updated = 'model' in change
        ? await setWikiExtractorModel(change.cli, change.model)
        : await setWikiExtractorCli(change.cli);
      setLoad(current => {
        if (current.status !== 'ready') return current;
        const settings = current.settings;
        return {
          status: 'ready',
          settings: 'model' in updated
            ? {...settings, models: {...settings.models, [updated.cli]: updated.model}}
            : {...settings, cli: updated.cli},
        };
      });
    } catch {
      setNotice('위키 설정을 저장할 수 없습니다.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <section class="card" aria-label="위키 모델 설정">
      <div class="card-header">
        <div>
          <div class="card-title">위키 모델 설정</div>
          <div class="card-sub">모든 프로젝트에 적용되는 사용자 설정입니다.</div>
        </div>
      </div>
      {load.status === 'loading' && <div class="empty-note" role="status">설정을 불러오는 중…</div>}
      {load.status === 'failed' && (
        <div class="setting-row">
          <span class="card-sub" role="status">위키 설정을 불러올 수 없습니다.</span>
          <button class="btn btn-sm" type="button" onClick={retry}>다시 조회</button>
        </div>
      )}
      {load.status === 'ready' && (
        <WikiExtractorPanel settings={load.settings} saving={saving} onSave={change => void save(change)} />
      )}
      {notice && <div class="empty-note" role="status">{notice}</div>}
    </section>
  );
}

function WikiExtractorPanel({settings, saving, onSave}: {
  settings: WikiExtractorSettings;
  saving: boolean;
  onSave: (change: SettingsChange) => void;
}) {
  const cli = settings.cli;
  return (
    <>
      <div class="setting-row">
        <label>위키 생성·검수 CLI
          <select value={cli} disabled={saving}
            onChange={event => onSave({cli: event.currentTarget.value as WikiExtractorSettings['cli']})}>
            <option value="host">호스트 따라가기</option>
            <option value="claude">Claude</option>
            <option value="codex">Codex</option>
            <option value="hermes">Hermes</option>
          </select>
        </label>
      </div>
      {cli !== 'host' && (
        <WikiExtractorModelSelect key={cli} cli={cli} model={settings.models[cli]}
          defaultModel={settings.defaultModels[cli]} disabled={saving}
          onChange={model => onSave({cli, model})} />
      )}
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>호스트</th><th>모델</th><th>생성 effort</th><th>검수 effort</th><th>중복 검토 effort</th></tr></thead>
          <tbody>
            {(['claude', 'codex', 'hermes'] as const).map(engine => {
              const model = settings.models[engine] ?? settings.defaultModels[engine];
              const effort = engine === 'hermes' ? null : settings.reasoningEffort[engine];
              return (
                <tr key={engine}>
                  <td>{EXTRACTOR_CLI_NAMES[engine]}</td>
                  <td class="mono">{safeText(model ?? `${EXTRACTOR_CLI_NAMES[engine]} 기본 모델`)}</td>
                  <td>{safeText(effort?.generation ?? '—')}</td>
                  <td>{safeText(effort?.verify ?? '—')}</td>
                  <td>{safeText(effort?.semanticDedup ?? '—')}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}
