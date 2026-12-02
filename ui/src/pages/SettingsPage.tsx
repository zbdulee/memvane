import {useEffect, useState} from 'preact/hooks';
import {
  getWikiExtractorModels, getWikiExtractorSettings, setWikiExtractorCli, setWikiExtractorEffort, setWikiExtractorModel,
} from '../api/client';
import type {
  WikiExtractorCli, WikiExtractorCliChoice, WikiExtractorCliSetting, WikiExtractorEffort, WikiExtractorEffortSetting,
  WikiExtractorModelCatalog, WikiExtractorModelSetting, WikiExtractorPhase, WikiExtractorSettings,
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

function WikiExtractorCliOptions() {
  return <>{Object.entries(EXTRACTOR_CLI_NAMES).map(([id, name]) => <option key={id} value={id}>{name}</option>)}</>;
}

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

function useModelCatalog(cli: WikiExtractorCli, enabled: boolean) {
  const [catalog, setCatalog] = useState<WikiExtractorModelCatalog | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled) return;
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
  }, [cli, enabled, attempt]);

  const retry = () => {
    setCatalog(null);
    setAttempt(value => value + 1);
  };
  return {catalog, models: new Map(catalog?.models.map(({id, label}) => [id, label])), retry};
}

function getPhaseClis(settings: WikiExtractorSettings): Record<WikiExtractorPhase, WikiExtractorCliChoice> {
  return settings.phaseClis ?? {generation: settings.cli, verify: 'host', semanticDedup: 'host'};
}

function PhaseCliSelect({label, choice, cli, legacyBackground, saving, onSelect, onHostEdit}: {
  label: string;
  choice: WikiExtractorCliChoice;
  cli: WikiExtractorCli;
  legacyBackground: WikiExtractorCliChoice;
  saving: boolean;
  onSelect: (value: WikiExtractorCliChoice) => void;
  onHostEdit: (value: WikiExtractorCli) => void;
}) {
  return (
    <div class="wiki-settings-control">
      <select aria-label={`${label} 실행 CLI`} value={choice} disabled={saving}
        aria-describedby={choice === 'host' ? 'wiki-host-mode-note' : undefined}
        onChange={event => onSelect(event.currentTarget.value as WikiExtractorCliChoice)}>
        <option value="host">호스트 따라가기</option>
        <WikiExtractorCliOptions />
      </select>
      {choice === 'host' && (
        <label class="card-sub">호스트 설정 편집
          <select aria-label={`${label} 호스트 설정 편집`} value={cli} disabled={saving}
            onChange={event => onHostEdit(event.currentTarget.value as WikiExtractorCli)}>
            <WikiExtractorCliOptions />
          </select>
        </label>
      )}
      {legacyBackground !== 'host' && (
        <div class="card-sub">
          기존 백그라운드 설정 {EXTRACTOR_CLI_NAMES[legacyBackground]}
          <button class="btn btn-sm" type="button" disabled={saving}
            onClick={() => onSelect('host')}>호스트 따라가기 적용</button>
        </div>
      )}
    </div>
  );
}

function WikiExtractorModelPanel({settings, saving, onSave}: {
  settings: WikiExtractorSettings;
  saving: boolean;
  onSave: (change: SettingsChange) => void;
}) {
  const [hostEditors, setHostEditors] = useState<Partial<Record<WikiExtractorPhase, WikiExtractorCli>>>({});
  const [commonCli, setCommonCli] = useState<WikiExtractorCli>('codex');
  const [commonOpen, setCommonOpen] = useState(false);
  const phaseClis = getPhaseClis(settings);
  const rows = PHASES.map(([phase, label]) => {
    const choice = phaseClis[phase];
    const cli = choice === 'host' ? hostEditors[phase] ?? 'codex' : choice;
    return {phase, label, choice, cli};
  });
  const activeClis = new Set(rows.map(row => row.cli));
  if (commonOpen) activeClis.add(commonCli);
  const catalogs = {
    claude: useModelCatalog('claude', activeClis.has('claude')),
    codex: useModelCatalog('codex', activeClis.has('codex')),
    hermes: useModelCatalog('hermes', activeClis.has('hermes')),
  };
  const commonCatalog = catalogs[commonCli];
  const defaultModel = settings.defaultModels[commonCli];

  return (
    <>
      {rows.some(row => row.choice === 'host') && (
        <p class="card-sub" id="wiki-host-mode-note">호스트 따라가기에서는 생성은 작업을 등록한 CLI가, 검수는 카드를 생성한 CLI가 맡습니다.</p>
      )}
      <div class="table-wrap">
        <table class="wiki-settings-table" aria-label="단계별 위키 실행 설정">
          <thead>
            <tr><th scope="col">단계</th><th scope="col">실행 CLI</th><th scope="col">모델</th><th scope="col">Effort</th></tr>
          </thead>
          <tbody>
            {rows.map(({phase, label, choice, cli}, index) => {
              const {catalog, models, retry} = catalogs[cli];
              const commonModel = settings.models[cli] ?? settings.defaultModels[cli] ?? `${EXTRACTOR_CLI_NAMES[cli]} 기본 모델`;
              const firstForCli = rows.findIndex(row => row.cli === cli) === index;
              const legacyBackground = phase === 'semanticDedup' && choice === 'host'
                ? settings.backgroundDedupCli ?? settings.cli : 'host';
              return (
                <tr key={phase}>
                  <th scope="row">{label}</th>
                  <td>
                    <PhaseCliSelect label={label} choice={choice} cli={cli} legacyBackground={legacyBackground}
                      saving={saving} onSelect={value => onSave({phase, cli: value})}
                      onHostEdit={host => setHostEditors(current => ({...current, [phase]: host}))} />
                  </td>
                  <td>
                    <div class="wiki-settings-control">
                      <WikiExtractorModelSelect label={`${label} 모델`} models={models}
                        model={settings.phaseModels?.[cli]?.[phase] ?? null}
                        defaultLabel={`공통 모델 (${safeText(commonModel)})`}
                        disabled={saving} onChange={model => onSave({cli, phase, model})} />
                      {firstForCli && <ModelCatalogStatus cli={cli} catalog={catalog} onRetry={retry} />}
                    </div>
                  </td>
                  <td><select aria-label={`${label} effort`} value={settings.reasoningEffort[cli][phase]} disabled={saving}
                    onChange={event => onSave({cli, phase, effort: event.currentTarget.value as WikiExtractorEffort})}>
                    {EFFORT_OPTIONS.map(level => <option key={level} value={level}>{level}</option>)}
                  </select></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <details class="wiki-settings-common" onToggle={event => setCommonOpen(event.currentTarget.open)}>
        <summary>CLI별 공통 모델</summary>
        <div class="setting-row">
          <select aria-label="공통 모델을 편집할 CLI" value={commonCli} disabled={saving}
            onChange={event => setCommonCli(event.currentTarget.value as WikiExtractorCli)}>
            <WikiExtractorCliOptions />
          </select>
          <WikiExtractorModelSelect label="공통 모델" models={commonCatalog.models} model={settings.models[commonCli]}
            defaultLabel={defaultModel === null ? `${EXTRACTOR_CLI_NAMES[commonCli]} 기본 모델` : `기본값 (${safeText(defaultModel)})`}
            disabled={saving} onChange={model => onSave({cli: commonCli, model})} />
          <ModelCatalogStatus cli={commonCli} catalog={commonCatalog.catalog} onRetry={commonCatalog.retry} />
        </div>
      </details>
    </>
  );
}

type SettingsLoadState =
  | {status: 'loading'}
  | {status: 'failed'}
  | {status: 'ready'; settings: WikiExtractorSettings};

type SettingsChange =
  | WikiExtractorCliSetting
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
  return {
    ...settings,
    phaseClis: {...getPhaseClis(settings), [change.phase]: change.cli},
    backgroundDedupCli: change.phase === 'semanticDedup' ? change.cli : settings.backgroundDedupCli ?? settings.cli,
  };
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
        : await setWikiExtractorCli(change);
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
        <WikiExtractorModelPanel settings={load.settings} saving={saving}
          onSave={change => void save(change)} />
      )}
      {notice && <div class="empty-note" role="status">{notice}</div>}
    </section>
  );
}
