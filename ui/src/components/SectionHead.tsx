import type {ComponentChildren} from 'preact';
import {useId, useState} from 'preact/hooks';

/** Section title with its actions; the background explanation stays folded behind 「설명」. */
export function SectionHead(props: {
  title: ComponentChildren;
  /** Facts that stay visible beside the title. */
  meta?: ComponentChildren;
  help?: ComponentChildren;
  children?: ComponentChildren;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <>
      <div class="card-header">
        <h2 class="card-title">{props.title}</h2>
        {props.meta === undefined ? null : <span class="card-sub">{props.meta}</span>}
        {props.help === undefined ? null : (
          <button type="button" class="link-btn" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
            설명
          </button>
        )}
        {props.children === undefined ? null : <div class="card-actions">{props.children}</div>}
      </div>
      {props.help === undefined ? null : <div id={id} class="help-note" hidden={!open}>{props.help}</div>}
    </>
  );
}
