import type {ComponentChildren} from 'preact';

/** Only `red` (failed, over its limit) and `amber` (worth a look) carry a mark and a color. */
export type Tone = 'green' | 'amber' | 'red' | 'blue' | 'purple' | 'muted';

export function Dot({tone}: {tone: Tone}) {
  if (tone !== 'red' && tone !== 'amber') return null;
  return <span class={`dot ${tone}`} aria-hidden="true">{tone === 'red' ? '●' : '▲'}</span>;
}

export function Badge(props: {tone: Tone; mono?: boolean; title?: string; children: ComponentChildren}) {
  return (
    <span class={`badge badge-${props.tone}${props.mono === true ? ' mono' : ''}`} title={props.title}>
      <Dot tone={props.tone} />{props.children}
    </span>
  );
}
