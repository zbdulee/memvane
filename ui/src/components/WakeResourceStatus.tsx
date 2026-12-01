import {useEffect, useState} from 'preact/hooks';
import {getWakeResources} from '../api/client';
import type {WakeResources} from '../api/types';
import {formatClock, formatCount} from '../text';
import {Badge} from './Badge';

const POLL_MS = 15_000;
const PRESSURE_LEVEL = {normal: '정상', warning: '경고', critical: '심각'};

function Metric({label, current, limit, ready}: {
  label: string;
  current: string;
  limit: string;
  ready: boolean | null;
}) {
  return (
    <div class="wake-resource-metric">
      <span class="kpi-label">{label}</span>
      <strong class="mono">{current}</strong>
      <span class="card-sub">{limit}</span>
      {ready === false ? <Badge tone="amber">기준 미충족</Badge> : null}
    </div>
  );
}

function pressureMetric(pressure: WakeResources['pressure']) {
  if (pressure === null) {
    return <Metric label="OS 메모리 압력" current="측정 불가" limit="OS별 기준" ready={null} />;
  }
  const {kind, percent, limitPercent, level, ready} = pressure;
  const measured = percent === null ? '측정 불가' : `${percent}%`;
  const criterion = kind === 'macos' ? `가용 비율 ${limitPercent}% 이상 · 심각 제외` : `PSI full ${limitPercent}% 미만`;
  return (
    <Metric
      label={kind === 'macos' ? 'OS 가용 메모리 비율' : 'OS 메모리 압력'}
      current={level === null ? measured : `${measured} · ${PRESSURE_LEVEL[level]}`}
      limit={criterion}
      ready={ready}
    />
  );
}

export function WakeResourceStatus() {
  const [snapshot, setSnapshot] = useState<WakeResources | null | 'unavailable'>(null);
  useEffect(() => {
    const controller = new AbortController();
    let inFlight = false;
    const refresh = () => {
      if (document.hidden || inFlight) return;
      inFlight = true;
      getWakeResources(controller.signal).then(
        value => { if (!controller.signal.aborted) setSnapshot(value); },
        () => { if (!controller.signal.aborted) setSnapshot('unavailable'); },
      ).finally(() => { inFlight = false; });
    };
    refresh();
    const timer = window.setInterval(refresh, POLL_MS);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, []);

  if (snapshot === null) return <p class="card-sub">시스템 자원 측정 중…</p>;
  if (snapshot === 'unavailable') return <p class="card-sub">시스템 자원을 조회하지 못했습니다.</p>;
  const {memory, cpu, pressure, sampledAt, ready} = snapshot;
  return (
    <div class="wake-resources" aria-label="학습·자동 유지보수 실행 기준">
      <div class="wake-resource-heading">
        <strong>학습·자동 유지보수 실행 기준</strong>
        {ready === null ? <Badge tone="muted">측정값 일부 없음</Badge>
          : <Badge tone={ready ? 'green' : 'amber'}>{ready ? '자원 기준 충족' : '자원 기준 미충족'}</Badge>}
        <time class="card-sub" dateTime={sampledAt}>측정 {formatClock(sampledAt)}</time>
      </div>
      <div class="wake-resource-grid">
        <Metric
          label="가용 메모리"
          current={memory.availableMib === null ? '측정 불가' : `${formatCount(memory.availableMib)} MiB`}
          limit={`${formatCount(memory.minAvailableMib)} MiB 이상`}
          ready={memory.availableMib === null ? null : memory.availableMib >= memory.minAvailableMib}
        />
        <Metric
          label="CPU 부하 · 코어당 1분 평균"
          current={cpu.loadPerCore === null ? '측정 불가' : cpu.loadPerCore.toFixed(3)}
          limit={`${cpu.maxLoadPerCore.toFixed(3)} 이하`}
          ready={cpu.loadPerCore === null ? null : cpu.loadPerCore <= cpu.maxLoadPerCore}
        />
        {pressureMetric(pressure)}
      </div>
      <p class="card-sub">실행 시각·잠금·복구 상태도 시작 여부에 영향을 줍니다. 색인·위키는 단계별 기준을 따릅니다.</p>
    </div>
  );
}
