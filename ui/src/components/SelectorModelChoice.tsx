import {useEffect, useState} from 'preact/hooks';
import {getSelectorModels, selectSelectorModel} from '../api/client';
import type {InstallId, SelectorModel, SelectorModels} from '../api/types';
import {formatCount, safeText} from '../text';

function score(value: number | null): string {
  return value === null ? '—' : `${(value * 100).toFixed(1)}%`;
}

function modelLabel(model: SelectorModel): string {
  const id = model.id === 'base' ? '기본 모델' : safeText(model.id);
  const name = model.available === false ? `${id} · 학습 근거 확인 불가` : id;
  if (model.exactRate === null && model.microF1 === null) return `${name} · 점수 없음`;
  const source = model.scoreKind === 'evaluation' ? '검증' : '운영';
  const count = model.cases === null ? '' : ` ${formatCount(model.cases)}건`;
  return `${name} · ${source}${count} · 정확 ${score(model.exactRate)} · F1 ${score(model.microF1)}`;
}

export function SelectorModelChoice({installId, checkpoint, onApplied}: {
  installId: InstallId;
  checkpoint: string | null;
  onApplied: () => void;
}) {
  const [models, setModels] = useState<SelectorModels | null>(null);
  const [version, setVersion] = useState(0);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getSelectorModels(installId, controller.signal).then(
      value => { if (!controller.signal.aborted) setModels(value); },
      () => { if (!controller.signal.aborted) setModels({status: 'unavailable', activeId: null, revision: null, choices: []}); },
    );
    return () => controller.abort();
  }, [installId, checkpoint, version]);

  if (models === null) return <p class="card-sub">사용 가능한 모델을 불러오는 중…</p>;
  if (models.choices.length === 0 || models.activeId === null) {
    return <p class="card-sub">사용 가능한 모델 정보를 확인할 수 없습니다.</p>;
  }
  const apply = (id: string) => {
    const selected = models.choices.find(model => model.id === id);
    const active = models.choices.find(model => model.id === models.activeId);
    if (selected === undefined || selected === active || selected.available === false || models.revision === null) return;
    const current = active === undefined ? safeText(models.activeId ?? '—') : modelLabel(active);
    const confirmed = window.confirm(
      `이 프로젝트의 Selector 모델을 변경하시겠습니까?\n\n현재 모델\n${current}\n\n선택한 모델\n${modelLabel(selected)}`,
    );
    if (!confirmed) return;
    setSaving(true);
    setMessage(null);
    selectSelectorModel(installId, id, models.revision).then(
      () => { setMessage('선택한 모델을 적용했습니다.'); onApplied(); },
      () => { setMessage('모델 변경이 완료되지 않았습니다. 현재 목록을 다시 확인했습니다.'); },
    ).finally(() => {
      setSaving(false);
      setVersion(previous => previous + 1);
    });
  };

  return (
    <div class="selector-model-choice">
      <label>
        <span>사용할 모델</span>
        <select disabled={saving || models.revision === null || models.choices.length < 2} value={models.activeId}
          onChange={event => {
            const input = event.currentTarget;
            const id = input.value;
            input.value = models.activeId ?? '';
            apply(id);
          }}>
          {models.choices.map(model => <option key={model.id} value={model.id}
            disabled={model.available === false}>{modelLabel(model)}</option>)}
        </select>
      </label>
      {message === null ? null : <p class="card-sub" role="status">{message}</p>}
    </div>
  );
}
