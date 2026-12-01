import {useEffect, useState} from 'preact/hooks';
import {
  getWikiExtractorModels, getWikiExtractorSettings, setWikiExtractorCli, setWikiExtractorEffort, setWikiExtractorModel,
} from '../api/client';
import type {
  WikiExtractorCli, WikiExtractorEffort, WikiExtractorEffortSetting, WikiExtractorModelCatalog, WikiExtractorPhase,
  WikiExtractorSettings,
} from '../api/types';
import {TeacherModelPanel} from '../components/TeacherModelPanel';
import {safeText} from '../text';

const EXTRACTOR_CLI_NAMES = {claude: 'Claude', codex: 'Codex', hermes: 'Hermes'} as const;
const EFFORT_COLUMNS: readonly [WikiExtractorPhase, string][] = [
  ['generation', '생성 effort'],
  ['verify', '검수 effort'],
  ['semanticDedup', '중복 검토 effort'],
];
const EFFORT_OPTIONS: readonly WikiExtractorEffort[] = ['low', 'medium', 'high', 'xhigh'];

interface WikiExtractorModelSelectProps {
  cli: WikiExtractorCli;
  model: string | null;
  defaultModel: string | null;
  disabled: boolean;
  onChange: (model: string | null) => void;
}

function ModelCatalogStatus({cli, catalog, onRetry}: {
  cli: WikiExtractorCli;
  catalog: WikiExtractorModelCatalog | null;
  onRetry: () => void;
}) {
  if (catalog === null) return <span class="card-sub" role="status">모델 목록 조회 중…</span>;
  const activeProvider = cli === 'hermes' ? catalog.activeProvider : undefined;
  return (
    <>
      {activeProvider && <span class="card-sub">현재 공급자 {safeText(activeProvider)}</span>}
      {catalog.status === 'unavailable' && <>
        <span class="card-sub" role="status">모델 목록을 불러올 수 없습니다.</span>
        <button class="btn btn-sm" type="button" onClick={onRetry}>다시 조회</button>
      </>}
    </>
  );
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
      <ModelCatalogStatus cli={cli} catalog={catalog} onRetry={retry} />
    </div>
  );
}

type SettingsLoadState =
  | {status: 'loading'}
  | {status: 'failed'}
  | {status: 'ready'; settings: WikiExtractorSettings};

type SettingsChange =
  | {cli: WikiExtractorSettings['cli']}
  | {cli: WikiExtractorCli; model: string | null}
  | WikiExtractorEffortSetting;

function applySettingsChange(settings: WikiExtractorSettings, change: SettingsChange): WikiExtractorSettings {
  if ('effort' in change) {
    const {cli, phase, effort} = change;
    return {
      ...settings,
      reasoningEffort: {
        ...settings.reasoningEffort,
        [cli]: {...settings.reasoningEffort[cli], [phase]: effort},
      },
    };
  }
  if ('model' in change) return {...settings, models: {...settings.models, [change.cli]: change.model}};
  return {...settings, cli: change.cli};
}

export function SettingsPage() {
  return (
    <>
      <WikiExtractorSettingsCard />
      <TeacherModelPanel />
    </>
  );
}

function WikiExtractorSettingsCard() {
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
      const updated = 'effort' in change ? await setWikiExtractorEffort(change)
        : 'model' in change ? await setWikiExtractorModel(change.cli, change.model)
        : await setWikiExtractorCli(change.cli);
      setLoad(current => {
        if (current.status !== 'ready') return current;
        return {status: 'ready', settings: applySettingsChange(current.settings, updated)};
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
          <thead>
            <tr><th>호스트</th><th>모델</th>
              {EFFORT_COLUMNS.map(([phase, label]) => <th key={phase}>{label}</th>)}
            </tr>
          </thead>
          <tbody>
            {(['claude', 'codex', 'hermes'] as const).map(engine => {
              const model = settings.models[engine] ?? settings.defaultModels[engine];
              const effort = settings.reasoningEffort[engine];
              return (
                <tr key={engine}>
                  <td>{EXTRACTOR_CLI_NAMES[engine]}</td>
                  <td class="mono">{safeText(model ?? `${EXTRACTOR_CLI_NAMES[engine]} 기본 모델`)}</td>
                  {EFFORT_COLUMNS.map(([phase, label]) => (
                    <td key={phase}>
                      <select aria-label={`${EXTRACTOR_CLI_NAMES[engine]} ${label}`} value={effort[phase]} disabled={saving}
                        onChange={event => onSave({cli: engine, phase, effort: event.currentTarget.value as WikiExtractorEffort})}>
                        {EFFORT_OPTIONS.map(level => <option key={level} value={level}>{level}</option>)}
                      </select>
                    </td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}
