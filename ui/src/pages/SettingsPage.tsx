import {useEffect, useState} from 'preact/hooks';
import {
  getWikiExtractorModels, getWikiExtractorSettings, setWikiExtractorCli, setWikiExtractorEffort, setWikiExtractorModel,
} from '../api/client';
import type {
  WikiExtractorCli, WikiExtractorCliChoice, WikiExtractorCliSetting, WikiExtractorEffort, WikiExtractorEffortSetting,
  WikiExtractorModelCatalog, WikiExtractorModelSetting, WikiExtractorPhase, WikiExtractorSettings,
} from '../api/types';
import {SearchNeedSettingsPanel} from '../components/SearchNeedSettingsPanel';
import {TeacherModelPanel} from '../components/TeacherModelPanel';
import {safeText} from '../text';

const EXTRACTOR_CLI_NAMES = {claude: 'Claude', codex: 'Codex', hermes: 'Hermes'} as const;
const PHASES: readonly [WikiExtractorPhase, string][] = [
  ['generation', '생성'],
  ['verify', '검수'],
  ['semanticDedup', '중복 검토'],
];
const EFFORT_OPTIONS: readonly WikiExtractorEffort[] = ['low', 'medium', 'high', 'xhigh'];
const ALL_CLIS: readonly WikiExtractorCli[] = ['claude', 'codex', 'hermes'];
const DEFAULT_EFFORTS: Record<WikiExtractorPhase, WikiExtractorEffort> = {
  generation: 'low',
  verify: 'low',
  semanticDedup: 'medium',
};

function WikiExtractorCliOptions({clis}: {clis: readonly WikiExtractorCli[]}) {
  return <>{clis.map(id => <option key={id} value={id}>{EXTRACTOR_CLI_NAMES[id]}</option>)}</>;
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
      {Array.from(models, ([id, text]) => <option key={id} value={id}>{safeText(text || id)}</option>)}
    </select>
  );
}

function useModelCatalog(cli: WikiExtractorCli, enabled: boolean) {
  const [catalog, setCatalog] = useState<WikiExtractorModelCatalog | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    setCatalog(current => (current?.status === 'available' ? current : null));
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

function PhaseCliSelect({label, choice, installedClis, legacyBackground, saving, onSelect}: {
  label: string;
  choice: WikiExtractorCliChoice;
  installedClis: readonly WikiExtractorCli[];
  legacyBackground: WikiExtractorCliChoice;
  saving: boolean;
  onSelect: (value: WikiExtractorCliChoice) => void;
}) {
  const missingSaved = choice !== 'host' && !installedClis.includes(choice);
  return (
    <div class="wiki-settings-control">
      <select aria-label={`${label} 실행 CLI`} value={choice} disabled={saving}
        aria-describedby={choice === 'host' ? 'wiki-host-mode-note' : undefined}
        onChange={event => onSelect(event.currentTarget.value as WikiExtractorCliChoice)}>
        <option value="host">호스트 따라가기</option>
        <WikiExtractorCliOptions clis={installedClis} />
        {missingSaved && <option value={choice}>{EXTRACTOR_CLI_NAMES[choice]} (미설치)</option>}
      </select>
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

function hostDefaultSummary(installedClis: readonly WikiExtractorCli[], defaultModels: WikiExtractorSettings['defaultModels']): string {
  return installedClis
    .map(cli => `${EXTRACTOR_CLI_NAMES[cli]}: ${defaultModels[cli] ?? '기본 모델'}`)
    .join(' · ');
}

function defaultModelLabel(settings: WikiExtractorSettings, cli: WikiExtractorCli): string {
  const fallback = settings.models[cli] ?? settings.defaultModels[cli];
  return fallback === null ? `${EXTRACTOR_CLI_NAMES[cli]} 기본 모델` : `기본값 (${safeText(fallback)})`;
}

function PhaseRow({phase, label, choice, settings, installedClis, catalogs, firstForCli, saving, onSave}: {
  phase: WikiExtractorPhase;
  label: string;
  choice: WikiExtractorCliChoice;
  settings: WikiExtractorSettings;
  installedClis: readonly WikiExtractorCli[];
  catalogs: Record<WikiExtractorCli, ReturnType<typeof useModelCatalog>>;
  firstForCli: boolean;
  saving: boolean;
  onSave: (change: SettingsChange) => void;
}) {
  const legacyBackground = phase === 'semanticDedup' && choice === 'host'
    ? settings.backgroundDedupCli ?? settings.cli : 'host';
  return (
    <tr>
      <th scope="row">{label}</th>
      <td>
        <PhaseCliSelect label={label} choice={choice} installedClis={installedClis}
          legacyBackground={legacyBackground} saving={saving}
          onSelect={value => onSave({phase, cli: value})} />
      </td>
      <td>
        {choice === 'host' ? (
          <span class="wiki-auto-value">자동 (호스트 기본 모델)</span>
        ) : (
          <div class="wiki-settings-control">
            <WikiExtractorModelSelect label={`${label} 모델`} models={catalogs[choice].models}
              model={settings.phaseModels?.[choice]?.[phase] ?? null}
              defaultLabel={defaultModelLabel(settings, choice)}
              disabled={saving} onChange={model => onSave({cli: choice, phase, model})} />
            {firstForCli && <ModelCatalogStatus cli={choice} catalog={catalogs[choice].catalog} onRetry={catalogs[choice].retry} />}
          </div>
        )}
      </td>
      <td>
        {choice === 'host' ? (
          <span class="wiki-auto-value">자동 ({DEFAULT_EFFORTS[phase]})</span>
        ) : (
          <select aria-label={`${label} effort`} value={settings.reasoningEffort[choice][phase]} disabled={saving}
            onChange={event => onSave({cli: choice, phase, effort: event.currentTarget.value as WikiExtractorEffort})}>
            {EFFORT_OPTIONS.map(level => <option key={level} value={level}>{level}</option>)}
          </select>
        )}
      </td>
    </tr>
  );
}

function WikiExtractorModelPanel({settings, saving, onSave}: {
  settings: WikiExtractorSettings;
  saving: boolean;
  onSave: (change: SettingsChange) => void;
}) {
  const installedClis = settings.installedClis ?? ALL_CLIS;
  const phaseClis = getPhaseClis(settings);
  const rows = PHASES.map(([phase, label]) => ({phase, label, choice: phaseClis[phase]}));
  const activeClis = new Set(rows.map(row => row.choice).filter((choice): choice is WikiExtractorCli => choice !== 'host'));
  const catalogs = {
    claude: useModelCatalog('claude', activeClis.has('claude')),
    codex: useModelCatalog('codex', activeClis.has('codex')),
    hermes: useModelCatalog('hermes', activeClis.has('hermes')),
  };
  const hostSummary = hostDefaultSummary(installedClis, settings.defaultModels);

  return (
    <>
      {rows.some(row => row.choice === 'host') && (
        <p class="card-sub" id="wiki-host-mode-note">
          호스트 따라가기에서는 생성은 작업을 등록한 CLI가, 검수는 카드를 생성한 CLI가 맡으며 각 호스트의 기본 모델·effort를 자동 적용합니다.
          {hostSummary ? ` (${safeText(hostSummary)})` : ''}
        </p>
      )}
      <div class="table-wrap">
        <table class="wiki-settings-table" aria-label="단계별 위키 실행 설정">
          <thead>
            <tr><th scope="col">단계</th><th scope="col">실행 CLI</th><th scope="col">모델</th><th scope="col">Effort</th></tr>
          </thead>
          <tbody>
            {rows.map(({phase, label, choice}, index) => (
              <PhaseRow key={phase} phase={phase} label={label} choice={choice} settings={settings}
                installedClis={installedClis} catalogs={catalogs}
                firstForCli={choice !== 'host' && rows.findIndex(row => row.choice === choice) === index}
                saving={saving} onSave={onSave} />
            ))}
          </tbody>
        </table>
      </div>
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
      <SearchNeedSettingsPanel />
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
