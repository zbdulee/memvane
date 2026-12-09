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

_TS_RE = re.compile(
    r'^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6})\d*)?(?:Z|\+00:00)$'
)
_LABEL_RE = re.compile(r'[A-Z0-9]{2,12}')
_EDIT_KEY_RE = re.compile(r'-E(\d*)$')

_WAIT_SYNC_REMOTE = r'''
import json, os, sys
install_id, edit_sha = sys.argv[1:3]
path = os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id + '/events.jsonl')
if not os.path.isfile(path):
    print(json.dumps({'state': 'pending'}))
    raise SystemExit(0)
rows = []
with open(path, encoding='utf-8', errors='replace') as handle:
    for line in handle:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
last_idx = -1
for idx, row in enumerate(rows):
    prompt = row.get('prompt')
    if isinstance(prompt, dict) and prompt.get('sha256') == edit_sha:
        last_idx = idx
if last_idx < 0:
    print(json.dumps({'state': 'pending'}))
    raise SystemExit(0)
tail = rows[last_idx + 1:]
failed = [r for r in tail if r.get('event') == 'wake.sync' and r.get('outcome') == 'failed']
if failed:
    print(json.dumps({'state': 'failed', 'syncRow': failed[-1]}))
    raise SystemExit(0)
syncs = [r for r in tail if r.get('event') == 'wake.sync' and r.get('outcome') == 'indexed']
pubs = [r for r in tail if r.get('event') == 'index.publish' and r.get('outcome') == 'published']
if syncs and pubs:
    print(json.dumps({'state': 'indexed', 'syncRow': syncs[-1], 'publishRow': pubs[-1]}))
else:
    print(json.dumps({'state': 'pending'}))
'''

_COLLECT_REMOTE = r'''
import datetime, json, os, re, sqlite3, sys
install_id, project, all_hashes_raw, edit_hashes_raw, fields_raw, window_raw = sys.argv[1:7]
all_hashes = set(json.loads(all_hashes_raw))
edit_hashes = set(json.loads(edit_hashes_raw))
fields = json.loads(fields_raw)
window = float(window_raw)
base = os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id)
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

def row_sha(row):
    p = row.get('prompt')
    return p.get('sha256') if isinstance(p, dict) else None

rows = []
with open(base + '/events.jsonl', encoding='utf-8', errors='replace') as handle:
    for line in handle:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)

picked_idx = set()
for idx, row in enumerate(rows):
    sha = row_sha(row)
    if sha in all_hashes and (row.get('event') != 'recall' or sha not in edit_hashes):
        picked_idx.add(idx)

seen_edits = set()
sync_events = ('wake.sync', 'index.publish', 'recall.edit', 'posttool', 'gate')
for idx, row in enumerate(rows):
    sha = row_sha(row)
    if sha not in edit_hashes or sha in seen_edits:
        continue
    seen_edits.add(sha)
    start = parse_ts(row.get('ts'))
    if start is None:
        continue
    for j in range(idx + 1, len(rows)):
        nxt = rows[j]
        at = parse_ts(nxt.get('ts'))
        if at is None or (at - start) > window:
            break
        nsha = row_sha(nxt)
        if nxt.get('event') == 'update-queued' or nsha in edit_hashes or (nsha and nsha not in all_hashes):
            break
        if nsha is None and nxt.get('event') in sync_events:
            picked_idx.add(j)

picked = [{k: rows[i][k] for k in fields if k in rows[i]} for i in sorted(picked_idx)]
db = sqlite3.connect('file:%s/journal.sqlite?mode=rw' % base, uri=True)
try:
    db.execute('PRAGMA query_only = ON')
    record = json.loads(db.execute('select record from reader where id=1').fetchone()[0])
finally:
    db.close()
print(json.dumps({
    'rows': picked,
    'storedDev': record['project_node'][0],
    'storedIno': record['project_node'][1],
    'liveDev': os.stat(project).st_dev,
    'liveIno': os.stat(project).st_ino,
}))
'''


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_ts(value):
    """Parse an ISO-8601 UTC timestamp string into epoch seconds, or None."""
    if not isinstance(value, str):
        return None
    match = _TS_RE.match(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    micros = int((match.group(7) or '').ljust(6, '0'))
    return datetime(year, month, day, hour, minute, second, micros, tzinfo=timezone.utc).timestamp()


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


def _wait_remote_edit_sync(remote, install_id, edit_sha, *, timeout_s=EDIT_WINDOW_S,
                           poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic):
    """Poll remote events.jsonl until wake.sync(indexed)+index.publish(published) or wake.sync(failed)."""
    command = 'python3 -B - %s %s' % (shlex.quote(install_id), shlex.quote(edit_sha))
    deadline = clock() + timeout_s
    while True:
        code, out, err = remote.run(command, stdin=_WAIT_SYNC_REMOTE, timeout=60)
        if code:
            return {'settled': False, 'outcome': 'error', 'detail': err.strip()[:200]}
        status = json.loads(out.strip().splitlines()[-1])
        if status.get('state') in ('indexed', 'failed'):
            return {'settled': status.get('state') == 'indexed', 'outcome': status.get('state')}
        if clock() >= deadline:
            return {'settled': False, 'outcome': 'timeout'}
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
            remote, aged['installId'], prompt['sha256'],
            timeout_s=sync_timeout_s, poll_interval_s=poll_interval_s, pause=pause, clock=clock,
        )
        results.append({'name': name, 'sent': True, **sync_res})
        if not sync_res['settled']:
            return {'label': label, 'ok': False, 'prompts': results}
    return {'label': label, 'ok': True, 'prompts': results}


def aged_collect(remote, record, label, *, event_fields=None, edit_window_s=EDIT_WINDOW_S):
    """Collect Q1 RS-AGED rows and journal/live device numbers from the remote smoke account."""
    from scripts import release_smoke as rs
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    all_items = q_list + e_list
    all_hashes = [p['sha256'] for _, p in all_items]
    edit_hashes = [p['sha256'] for _, p in e_list]
    fields = list(event_fields if event_fields is not None else rs.EVENT_FIELDS)
    args = (aged['installId'], aged['fixture'], json.dumps(all_hashes),
            json.dumps(edit_hashes), json.dumps(fields), edit_window_s)
    command = 'python3 -B - %s' % ' '.join(shlex.quote(str(v)) for v in args)
    code, out, err = remote.run(command, stdin=_COLLECT_REMOTE, timeout=180)
    if code:
        raise RuntimeError('aged_collect failed: ' + err.strip()[:300])
    data = json.loads(out.strip().splitlines()[-1])
    data.update(label=label, prompts={name: p['sha256'] for name, p in all_items})
    (record_dir / ('aged-%s.json' % label)).write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8',
    )
    return data


def write_aged(record, before_label, after_label, *, out_dir=None):
    """Combine before and after aged-<label>.json into aged.json."""
    record_dir = Path(record)
    first = json.loads((record_dir / ('aged-%s.json' % before_label)).read_text(encoding='utf-8'))
    second = json.loads((record_dir / ('aged-%s.json' % after_label)).read_text(encoding='utf-8'))
    aged = {
        'before': first['rows'],
        'after': second['rows'],
        'storedDev': second['storedDev'],
        'liveDev': second['liveDev'],
        'labels': [before_label, after_label],
    }
    target = Path(out_dir) if out_dir else record_dir
    target.mkdir(parents=True, exist_ok=True)
    (target / 'aged.json').write_text(json.dumps(aged, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return aged
