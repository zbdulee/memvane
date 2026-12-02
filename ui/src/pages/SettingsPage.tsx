import {useEffect, useState} from 'preact/hooks';
import {
  getWikiExtractorModels, getWikiExtractorSettings, setWikiExtractorCli, setWikiExtractorEffort, setWikiExtractorModel,
} from '../api/client';
import type {
  WikiExtractorCli, WikiExtractorEffort, WikiExtractorEffortSetting, WikiExtractorModelCatalog, WikiExtractorPhase,
  WikiExtractorModelSetting, WikiExtractorSettings,
} from '../api/types';
import {TeacherModelPanel} from '../components/TeacherModelPanel';
import {safeText} from '../text';

const EXTRACTOR_CLI_NAMES = {claude: 'Claude', codex: 'Codex', hermes: 'Hermes'} as const;
const PHASES: readonly [WikiExtractorPhase, string][] = [
  ['generation', '생성'],
  ['verify', '검수'],
  ['semanticDedup', '중복 검토'],
];
const EFFORT_OPTIONS: readonly WikiExtractorEffort[] = ['low', 'medium', 'high', 'xhigh'];

interface WikiExtractorModelSelectProps {
  label: string;
  models: Map<string, string>;
  model: string | null;
  defaultLabel: string;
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

function WikiExtractorModelSelect({label, models, model, defaultLabel, disabled, onChange}: WikiExtractorModelSelectProps) {
  return (
    <select aria-label={label} value={model ?? ''} disabled={disabled}
      onChange={event => onChange(event.currentTarget.value || null)}>
      <option value="">{defaultLabel}</option>
      {model !== null && !models.has(model) && <option value={model}>{safeText(model)}</option>}
      {Array.from(models, ([id, label]) => <option key={id} value={id}>{safeText(label || id)}</option>)}
    </select>
  );
}

function WikiExtractorModelPanel({settings, saving, onSave}: {
  settings: WikiExtractorSettings;
  saving: boolean;
  onSave: (change: SettingsChange) => void;
}) {
  const [cli, setCli] = useState<WikiExtractorCli>(settings.cli === 'host' ? 'codex' : settings.cli);
  const [loaded, setCatalog] = useState<{cli: WikiExtractorCli; catalog: WikiExtractorModelCatalog} | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void getWikiExtractorModels(cli, controller.signal).then(
      result => {
        if (!controller.signal.aborted) setCatalog({cli, catalog: result});
      },
      () => {
        if (!controller.signal.aborted) setCatalog({cli, catalog: {models: [], status: 'unavailable'}});
      },
    );
    return () => controller.abort();
  }, [cli, attempt]);

  const catalog = loaded?.cli === cli ? loaded.catalog : null;
  const models = new Map(catalog?.models.map(({id, label}) => [id, label]));
  const model = settings.models[cli];
  const defaultModel = settings.defaultModels[cli];
  const commonModel = model ?? defaultModel ?? `${EXTRACTOR_CLI_NAMES[cli]} 기본 모델`;
  const phaseModels = settings.phaseModels?.[cli];
  const defaultLabel = defaultModel === null
    ? `${EXTRACTOR_CLI_NAMES[cli]} 기본 모델`
    : `기본값 (${safeText(defaultModel)})`;
  const retry = () => {
    setCatalog(null);
    setAttempt(value => value + 1);
  };

  return (
    <div class="table-wrap">
      <table class="data-table" aria-label="위키 모델 및 effort 설정">
        <thead>
          <tr>
            <th scope="row">위키 실행 CLI</th>
            <td colSpan={2}>
              <select aria-label="위키 실행 CLI" value={settings.cli} disabled={saving}
                onChange={event => onSave({cli: event.currentTarget.value as WikiExtractorSettings['cli']})}>
                <option value="host">호스트 따라가기</option>
                {Object.entries(EXTRACTOR_CLI_NAMES).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
              </select>
            </td>
          </tr>
          <tr>
            <th scope="row">설정할 CLI</th>
            <td colSpan={2}>
              <select aria-label="설정할 CLI" value={cli} disabled={saving}
                onChange={event => {
                  setCatalog(null);
                  setCli(event.currentTarget.value as WikiExtractorCli);
                }}>
                {Object.entries(EXTRACTOR_CLI_NAMES).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
              </select>
            </td>
          </tr>
          <tr>
            <th scope="row">공통 모델</th>
            <td colSpan={2}>
              <div class="setting-row">
                <WikiExtractorModelSelect label="공통 모델" models={models} model={model}
                  defaultLabel={defaultLabel} disabled={saving} onChange={model => onSave({cli, model})} />
                <ModelCatalogStatus cli={cli} catalog={catalog} onRetry={retry} />
              </div>
            </td>
          </tr>
          <tr><th scope="col">단계</th><th scope="col">모델</th><th scope="col">Effort</th></tr>
        </thead>
        <tbody>
          {PHASES.map(([phase, label]) => (
            <tr key={phase}>
              <th scope="row">{label}</th>
              <td><WikiExtractorModelSelect label={`${label} 모델`} models={models}
                model={phaseModels?.[phase] ?? null} defaultLabel={`공통 모델 (${safeText(commonModel)})`}
                disabled={saving} onChange={model => onSave({cli, phase, model})} /></td>
              <td><select aria-label={`${label} effort`} value={settings.reasoningEffort[cli][phase]} disabled={saving}
                onChange={event => onSave({cli, phase, effort: event.currentTarget.value as WikiExtractorEffort})}>
                {EFFORT_OPTIONS.map(level => <option key={level} value={level}>{level}</option>)}
              </select></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

type SettingsLoadState =
  | {status: 'loading'}
  | {status: 'failed'}
  | {status: 'ready'; settings: WikiExtractorSettings};

type SettingsChange =
  | {cli: WikiExtractorSettings['cli']}
  | WikiExtractorModelSetting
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
  if ('model' in change) {
    const {cli, phase, model} = change;
    if (phase === undefined) return {...settings, models: {...settings.models, [cli]: model}};
    return {
      ...settings,
      phaseModels: {...settings.phaseModels, [cli]: {...settings.phaseModels?.[cli], [phase]: model}},
    };
  }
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
        : 'model' in change ? await setWikiExtractorModel(change)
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
        <WikiExtractorModelPanel key={load.settings.cli} settings={load.settings} saving={saving}
          onSave={change => void save(change)} />
      )}
      {notice && <div class="empty-note" role="status">{notice}</div>}
    </section>
  );
}
