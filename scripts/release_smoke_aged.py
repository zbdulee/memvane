"""Q1 RS-AGED remote prompt generation, sequential sender, collector, and writer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex
import time
from datetime import datetime, timezone

QUESTION_CARDS = (5, 6, 7, 8, 9)
EDIT_CARD = 10
NO_TOOLS = '도구는 쓰지 말고 답만 해 줘. '
DEFAULT_EDITS = 3
EDIT_WINDOW_S = 300
DEFAULT_SCREEN = 'aged-claude'

_LABEL_RE = re.compile(r'[A-Z0-9]{2,12}')
_EDIT_KEY_RE = re.compile(r'-E(\d*)$')

# Shared by the waiter and the collector: the install log rows of the binding
# events with their log line number ``seq``, and whether each edit's paragraph
# is in the edit card's source file.
_READ_REMOTE = r'''
import datetime, hashlib, json, os, re, sys

def read_rows(install_id, events, fields):
    path = os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id + '/events.jsonl')
    rows = []
    if not os.path.isfile(path):
        return rows
    with open(path, encoding='utf-8', errors='replace') as handle:
        for seq, line in enumerate(handle):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and (events is None or row.get('event') in events):
                kept = {key: row[key] for key in fields if key in row}
                kept['seq'] = seq
                rows.append(kept)
    return rows

def row_sha(row):
    prompt = row.get('prompt')
    return prompt.get('sha256') if isinstance(prompt, dict) else None

def source_state(fixture, source, marks):
    try:
        with open(os.path.join(os.path.expanduser(fixture), source), 'rb') as handle:
            data = handle.read()
    except OSError:
        return {'sourceSha256': None, 'edited': [False for _ in marks]}
    text = data.decode('utf-8', 'replace')
    return {'sourceSha256': hashlib.sha256(data).hexdigest(), 'edited': [mark in text for mark in marks]}

ts_re = re.compile(r'^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6})\d*)?(?:Z|\+00:00)$')

def parse_ts(val):
    if not isinstance(val, str):
        return None
    m = ts_re.match(val.strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
    us = int((m.group(7) or '').ljust(6, '0'))
    return datetime.datetime(y, mo, d, h, mi, s, us, tzinfo=datetime.timezone.utc).timestamp()
'''

_WAIT_SYNC_REMOTE = _READ_REMOTE + r'''
install_id, edit_sha, events_raw, fields_raw, fixture, source, mark = sys.argv[1:8]
rows = read_rows(install_id, set(json.loads(events_raw)), json.loads(fields_raw))
last = max([i for i, row in enumerate(rows) if row_sha(row) == edit_sha], default=-1)
state = source_state(fixture, source, [mark])
print(json.dumps({'rows': rows[last:] if last >= 0 else [], 'edited': state['edited'][0],
                  'sourceSha256': state['sourceSha256']}))
'''

_COLLECT_REMOTE = _READ_REMOTE + r'''
import sqlite3
(install_id, project, question_raw, edit_raw, marks_raw, source, fields_raw, events_raw,
 bind_fields_raw, window_raw) = sys.argv[1:11]
questions, edits = set(json.loads(question_raw)), json.loads(edit_raw)
fields, bind_events, bind_fields = json.loads(fields_raw), set(json.loads(events_raw)), json.loads(bind_fields_raw)
window = float(window_raw)
every = read_rows(install_id, None, sorted(set(fields) | set(bind_fields)))
# The last attempt of each edit prompt opens the binding span; it ends a window after the last one.
lasts = [max([i for i, row in enumerate(every) if row.get('event') == 'recall' and row_sha(row) == sha],
             default=-1) for sha in edits]
span = []
if max(lasts, default=-1) >= 0:
    first = min(i for i in lasts if i >= 0)
    top = max(lasts)
    end_at = parse_ts(every[top].get('ts'))
    for row in every[first:]:
        at = parse_ts(row.get('ts'))
        if end_at is not None and at is not None and at - end_at > window:
            break
        if row.get('event') in bind_events:
            span.append({key: row[key] for key in bind_fields + ['seq'] if key in row})
picked = [{key: row[key] for key in fields if key in row} for row in every
          if (row.get('event') == 'recall' and row_sha(row) in questions)]
picked += [{key: row[key] for key in fields if key in row} for row in span
           if row.get('event') in ('wake.sync', 'index.publish')]
state = source_state(project, source, json.loads(marks_raw))
base = os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id)
db = sqlite3.connect('file:%s/journal.sqlite?mode=rw' % base, uri=True)
try:
    db.execute('PRAGMA query_only = ON')
    record = json.loads(db.execute('select record from reader where id=1').fetchone()[0])
finally:
    db.close()
print(json.dumps({
    'rows': picked,
    'bind': {'rows': span, 'edited': state['edited'], 'sourceSha256': state['sourceSha256']},
    'storedDev': record['project_node'][0],
    'storedIno': record['project_node'][1],
    'liveDev': os.stat(os.path.expanduser(project)).st_dev,
    'liveIno': os.stat(os.path.expanduser(project)).st_ino,
}))
'''


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _edit_paragraph(mark):
    return (
        '장기 설치 점검 메모 %s: 이 문단은 aged 설치의 편집 색인 확인을 위한 가상의 문장이다. ' % mark
        + '점검 항목은 수조 위치, 여과기 교체 주기, 담당 순번, 기록 양식, 보관 기한의 다섯 가지이고 '
        '각 항목은 가상의 운영 기록에서 한 줄씩 차지한다. 이 메모는 어떤 실제 문서의 내용도 아니며 '
        '업데이트 전후의 편집 색인과 sync 시간을 비교하는 데만 쓰인다. 문단의 끝에는 같은 표식을 한 번 더 적는다: %s.' % mark
    )


def _build_label_prompts(cards, label, edits):
    prompts = {}
    for number, index in enumerate(QUESTION_CARDS, 1):
        token = cards[index]['token']
        text = NO_TOOLS + '[aged %s] 확인 토큰 %s이 적힌 문서는 무엇에 관한 문서야?' % (label, token)
        prompts['%s-Q%d' % (label, number)] = {'text': text, 'mark': token, 'card': cards[index]['slug']}
    source = cards[EDIT_CARD]['source']
    slug = cards[EDIT_CARD]['slug']
    for number in range(1, edits + 1):
        mark = 'AGED%sE%d' % (label, number)
        text = (
            'Edit 도구로 %s 파일 맨 끝에 다음 문단을 그대로 추가해 줘. 셸 명령은 쓰지 말고 다른 파일은 건드리지 마. 문단: %s'
            % (source, _edit_paragraph(mark))
        )
        prompts['%s-E%d' % (label, number)] = {'text': text, 'mark': mark, 'card': slug}
    return prompts


def aged_prompts(record, label, *, edits=DEFAULT_EDITS):
    """Add Q1 RS-AGED question and edit prompts for one label to plan.json."""
    if not _LABEL_RE.fullmatch(label):
        raise ValueError('label must be 2-12 of A-Z 0-9')
    if edits < 1:
        raise ValueError('edits must be >= 1')
    record_dir = Path(record)
    plan_path = record_dir / 'plan.json'
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    prompts = _build_label_prompts(plan['cards'], label, edits)
    for name, prompt in prompts.items():
        if '\n' in prompt['text'] or '\r' in prompt['text']:
            raise ValueError('a prompt must be a single line')
        prompt.update(sha256=_sha256(prompt['text']), chars=len(prompt['text']))
        existing = plan['prompts'].get(name)
        if existing and existing['sha256'] != prompt['sha256']:
            raise ValueError('%s already differs in plan.json' % name)
        plan['prompts'][name] = prompt
        (record_dir / ('prompt-%s.txt' % name)).write_text(prompt['text'], encoding='utf-8')
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return {name: {'sha256': p['sha256'], 'card': p['card']} for name, p in prompts.items()}


def aged_send(remote, record, prompt_name, *, screen=DEFAULT_SCREEN, pause=time.sleep, **send_kwargs):
    """Send one Q1 RS-AGED prompt into the remote host screen session and log to sends.log."""
    from scripts import release_smoke as rs
    result = rs.send(remote, record, 'claude', prompt_name, screen=screen, pause=pause, **send_kwargs)
    line = '%s %s %s' % (_now_iso(), prompt_name, json.dumps(result))
    with (Path(record) / 'sends.log').open('a', encoding='utf-8') as log:
        log.write(line + '\n')
    return result


def _edit_source(plan):
    return plan['cards'][EDIT_CARD]['source']


def _wait_remote_edit_sync(remote, install_id, edit, *, fixture, source, timeout_s=EDIT_WINDOW_S,
                           poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic):
    """Poll the remote log until this edit is bound to an indexed sync and its publish, or its sync failed.

    The binding is ``release_smoke.bind_edit_samples``: the edit's paragraph is
    in the source file, the edit's own ``index`` hook row follows its last
    prompt row, and the sync pass started after that hook started.
    """
    from scripts import release_smoke as rs
    command = 'python3 -B - %s' % ' '.join(shlex.quote(str(value)) for value in (
        install_id, edit['sha256'], json.dumps(rs.AGED_BIND_EVENTS), json.dumps(rs.AGED_BIND_FIELDS),
        fixture, source, edit['mark']))
    deadline = clock() + timeout_s
    while True:
        code, out, err = remote.run(command, stdin=_WAIT_SYNC_REMOTE, timeout=60)
        if code:
            return {'settled': False, 'outcome': 'error', 'detail': err.strip()[:200]}
        data = json.loads(out.strip().splitlines()[-1])
        result, = rs.bind_edit_samples(data['rows'], [{'name': edit['name'], 'sha256': edit['sha256'],
                                                       'edited': data['edited']}])
        status = result['status']
        if status in ('bound', 'failed'):
            return {'settled': status == 'bound', 'outcome': status,
                    'generation': (result.get('sync') or {}).get('generation'),
                    'sourceSha256': data['sourceSha256']}
        if clock() >= deadline:
            return {'settled': False, 'outcome': 'timeout', 'binding': status}
        pause(poll_interval_s)


def _label_prompt_groups(plan, label):
    questions = {}
    edits = {}
    for name, prompt in plan['prompts'].items():
        if name.startswith(label + '-Q') and name[len(label) + 2:].isdigit():
            questions[int(name[len(label) + 2:])] = (name, prompt)
        elif name == label + '-E' or (name.startswith(label + '-E') and _EDIT_KEY_RE.search(name)):
            suffix = name[len(label) + 2:]
            edits[int(suffix) if suffix else 0] = (name, prompt)
    q_list = [questions[k] for k in sorted(questions)]
    e_list = [edits[k] for k in sorted(edits)]
    if len(q_list) != len(QUESTION_CARDS) or not e_list:
        raise ValueError('run aged_prompts %s first' % label)
    return q_list, e_list


def aged_run_label(remote, record, label, *, screen=DEFAULT_SCREEN, sync_timeout_s=EDIT_WINDOW_S,
                   poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic, **send_kwargs):
    """Send all Q1 prompts for one label sequentially, waiting for sync settlement after each edit."""
    from scripts import release_smoke as rs
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    results = []
    for name, _ in q_list:
        res = aged_send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
        results.append({'name': name, 'sent': rs.sent(res)})
        if not rs.sent(res):
            return {'label': label, 'ok': False, 'prompts': results}
    for name, prompt in e_list:
        res = aged_send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
        if not rs.sent(res):
            results.append({'name': name, 'sent': False})
            return {'label': label, 'ok': False, 'prompts': results}
        sync_res = _wait_remote_edit_sync(
            remote, aged['installId'], {'name': name, 'sha256': prompt['sha256'], 'mark': prompt['mark']},
            fixture=aged['fixture'], source=_edit_source(plan),
            timeout_s=sync_timeout_s, poll_interval_s=poll_interval_s, pause=pause, clock=clock,
        )
        results.append({'name': name, 'sent': True, **sync_res})
        if not sync_res['settled']:
            return {'label': label, 'ok': False, 'prompts': results}
    return {'label': label, 'ok': True, 'prompts': results}


def aged_collect(remote, record, label, *, event_fields=None, edit_window_s=EDIT_WINDOW_S):
    """Collect Q1 RS-AGED rows, the edit binding rows and journal/live device numbers."""
    from scripts import release_smoke as rs
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    fields = list(event_fields if event_fields is not None else rs.EVENT_FIELDS)
    args = (aged['installId'], aged['fixture'], json.dumps([p['sha256'] for _, p in q_list]),
            json.dumps([p['sha256'] for _, p in e_list]), json.dumps([p['mark'] for _, p in e_list]),
            _edit_source(plan), json.dumps(fields), json.dumps(rs.AGED_BIND_EVENTS),
            json.dumps(list(rs.AGED_BIND_FIELDS)), edit_window_s)
    command = 'python3 -B - %s' % ' '.join(shlex.quote(str(v)) for v in args)
    code, out, err = remote.run(command, stdin=_COLLECT_REMOTE, timeout=180)
    if code:
        raise RuntimeError('aged_collect failed: ' + err.strip()[:300])
    data = json.loads(out.strip().splitlines()[-1])
    bind = data.pop('bind')
    data['sync'] = {
        'edits': [{'name': name, 'sha256': prompt['sha256'], 'edited': edited}
                  for (name, prompt), edited in zip(e_list, bind['edited'])],
        'rows': bind['rows'], 'sourceSha256': bind['sourceSha256'],
    }
    data.update(label=label, prompts={name: p['sha256'] for name, p in q_list + e_list})
    (record_dir / ('aged-%s.json' % label)).write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8',
    )
    return data


def write_aged(record, before_label, after_label, *, out_dir=None):
    """Combine before and after aged-<label>.json into aged.json (in ``out_dir``, the Q2 record, when given)."""
    record_dir = Path(record)
    first = json.loads((record_dir / ('aged-%s.json' % before_label)).read_text(encoding='utf-8'))
    second = json.loads((record_dir / ('aged-%s.json' % after_label)).read_text(encoding='utf-8'))
    aged = {
        'before': first['rows'],
        'after': second['rows'],
        'beforeSync': first.get('sync'),
        'afterSync': second.get('sync'),
        'storedDev': second['storedDev'],
        'liveDev': second['liveDev'],
        'labels': [before_label, after_label],
    }
    target = Path(out_dir) if out_dir else record_dir
    target.mkdir(parents=True, exist_ok=True)
    (target / 'aged.json').write_text(json.dumps(aged, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return target / 'aged.json'
