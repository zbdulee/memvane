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
# events with their log line number ``seq``, the edit card source's bytes, and
# the store generations whose source rows first hold a revision of that path.
_READ_REMOTE = r'''
import datetime, hashlib, json, os, re, sqlite3, sys

def install_dir(install_id):
    return os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id)

def read_rows(install_id, events, fields):
    path = install_dir(install_id) + '/events.jsonl'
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

def source_state(fixture, source, mark):
    try:
        with open(os.path.join(os.path.expanduser(fixture), source), 'rb') as handle:
            data = handle.read()
    except OSError:
        return {'sha': None, 'marked': False}
    return {'sha': hashlib.sha256(data).hexdigest(), 'marked': bool(mark) and mark in data.decode('utf-8', 'replace')}

_SOURCE_JOIN = ('FROM s_sources s JOIN s_source_observations o ON o.observation_id = s.observation_id '
                'JOIN s_source_content c ON c.content_id = o.content_id ')
# The source intervals of these bytes for the path: their first ordinal and, while
# store retention keeps it, the generation that opened them (read only).
INTERVAL_SQL = ('SELECT s.gen_from, g.gen_id ' + _SOURCE_JOIN +
                'LEFT JOIN s_generations g ON g.view_id = s.view_id AND g.ordinal = s.gen_from '
                'WHERE s.path = ? AND c.source_sha = ? ORDER BY s.gen_from')
# The path's source bytes in the selected head of each view.
HEAD_SQL = ('SELECT c.source_sha FROM s_heads h JOIN s_sources s ON s.view_id = h.view_id '
            'AND s.gen_from <= h.ordinal AND (s.gen_to IS NULL OR s.gen_to > h.ordinal) '
            'JOIN s_source_observations o ON o.observation_id = s.observation_id '
            'JOIN s_source_content c ON c.content_id = o.content_id WHERE s.path = ?')

def store_read(install_id, path, shas):
    # {'head': [sha per view], 'intervals': {sha: [[ordinal, gen_id], ...]}}; None when unreadable.
    store = install_dir(install_id) + '/store.sqlite'
    if not os.path.isfile(store):
        return None
    try:
        db = sqlite3.connect('file:%s?mode=rw' % store, uri=True)
        try:
            db.execute('PRAGMA query_only = ON')
            head = [row[0] for row in db.execute(HEAD_SQL, (path,))]
            intervals = {sha: [list(row) for row in db.execute(INTERVAL_SQL, (path, sha))] for sha in shas}
            return {'head': head, 'intervals': intervals}
        finally:
            db.close()
    except sqlite3.Error:
        return None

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

_SOURCE_REMOTE = _READ_REMOTE + r'''
fixture, source = sys.argv[1:3]
print(json.dumps(source_state(fixture, source, '')))
'''

_WAIT_SYNC_REMOTE = _READ_REMOTE + r'''
install_id, fixture, source, mark, pre = sys.argv[1:6]
state = source_state(fixture, source, mark)
revision = state['sha'] if state['marked'] and state['sha'] not in (None, pre) else None
print(json.dumps({'sha': state['sha'], 'marked': state['marked'], 'revision': revision,
                  'store': store_read(install_id, source, [revision] if revision else [])}))
'''

_COLLECT_REMOTE = _READ_REMOTE + r'''
(install_id, project, question_raw, edit_raw, revisions_raw, marks_raw, source, fields_raw, events_raw,
 bind_fields_raw, window_raw) = sys.argv[1:12]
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
revisions = json.loads(revisions_raw)
store = store_read(install_id, source, [sha for sha in revisions if sha])
try:
    with open(os.path.join(os.path.expanduser(project), source), 'rb') as handle:
        data = handle.read()
    final = {'sha': hashlib.sha256(data).hexdigest(),
             'marked': [mark in data.decode('utf-8', 'replace') for mark in json.loads(marks_raw)]}
except OSError:
    final = {'sha': None, 'marked': []}
final['head'] = None if store is None else store['head']
db = sqlite3.connect('file:%s/journal.sqlite?mode=rw' % install_dir(install_id), uri=True)
try:
    db.execute('PRAGMA query_only = ON')
    record = json.loads(db.execute('select record from reader where id=1').fetchone()[0])
finally:
    db.close()
print(json.dumps({
    'rows': picked,
    'bind': {'rows': span, 'final': final,
             'intervals': [None if store is None else store['intervals'].get(sha, []) if sha else None
                           for sha in revisions]},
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


def _remote_json(remote, script, *args, timeout=60):
    command = 'python3 -B - %s' % ' '.join(shlex.quote(str(value)) for value in args)
    code, out, err = remote.run(command, stdin=script, timeout=timeout)
    if code:
        raise RuntimeError(err.strip()[:200])
    return json.loads(out.strip().splitlines()[-1])


def _wait_remote_edit_sync(remote, install_id, edit, *, fixture, source, pre_sha, timeout_s=EDIT_WINDOW_S,
                           poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic):
    """Poll the edit source and the store until the store head holds this attempt's bytes.

    ``pre_sha`` is the source's SHA-256 before the edit prompt was sent: the
    attempt applied the edit when the bytes changed and hold its mark, and
    those bytes are its revision. No sync pass is paired with the edit and a
    failed pass of another wake never settles it: only the head reaching the
    revision does, or the deadline. The returned ``attempt`` keeps the
    revision and its store intervals as seen then, because store retention
    later drops the closed source rows of old generations.
    """
    deadline = clock() + timeout_s
    while True:
        try:
            data = _remote_json(remote, _WAIT_SYNC_REMOTE, install_id, fixture, source, edit['mark'], pre_sha or '')
        except RuntimeError as error:
            return {'settled': False, 'outcome': 'error', 'detail': str(error)}
        revision, store = data['revision'], data['store']
        attempt = {'pre': pre_sha, 'sha': data['sha'], 'revision': revision,
                   'intervals': None if store is None or revision is None else store['intervals'].get(revision, [])}
        if revision is not None and store is not None and store['head'] == [revision]:
            return {'settled': True, 'outcome': 'indexed', 'attempt': attempt}
        if clock() >= deadline:
            state = 'no_edit' if revision is None else 'store_unreadable' if store is None else 'unindexed'
            return {'settled': False, 'outcome': 'timeout', 'state': state, 'attempt': attempt}
        pause(poll_interval_s)


def _attempts_path(record_dir, label):
    return record_dir / ('aged-%s-attempts.json' % label)


def _earlier_bytes(record_dir, label):
    """``[(label, name, pre, revision)]`` of every recorded attempt in the record directory."""
    out = []
    for path in sorted(Path(record_dir).glob('aged-*-attempts.json')):
        other = path.name[len('aged-'):-len('-attempts.json')]
        for name, attempt in json.loads(path.read_text(encoding='utf-8')).items():
            if isinstance(attempt, dict):
                out.append((other, name, attempt.get('pre'), attempt.get('revision')))
    return out


def _known_bytes(attempts, label, name):
    """Source bytes the run saw before, other than as the next attempt's starting point.

    Every edit appends, so an attempt's revision is the next attempt's ``pre``;
    a revision equal to another attempt's revision, or to a ``pre`` no attempt
    produced (the fixture's base bytes), repeats earlier bytes."""
    others = [entry for entry in attempts if (entry[0], entry[1]) != (label, name)]
    produced = {revision for _l, _n, _pre, revision in attempts if revision}
    return ({revision for _l, _n, _pre, revision in others if revision}
            | {pre for _l, _n, pre, _r in attempts if pre and pre not in produced})


def _merge_intervals(seen, now):
    """The source intervals the waiter saw and the collector sees, by first ordinal; None when neither read."""
    if seen is None and now is None:
        return None
    merged = {}
    for ordinal, generation in list(seen or ()) + list(now or ()):
        merged[ordinal] = merged.get(ordinal) or generation
    return [[ordinal, merged[ordinal]] for ordinal in sorted(merged)]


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
                   poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic, send=None, **send_kwargs):
    """Send all Q1 prompts for one label sequentially, waiting for sync settlement after each edit.

    ``send`` replaces ``aged_send`` (same arguments and result) for a caller that drives the session itself.
    """
    from scripts import release_smoke as rs
    send = send or aged_send
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    results, attempts = [], {}
    attempts_file = _attempts_path(record_dir, label)
    attempts_file.unlink(missing_ok=True)  # attempts of an earlier run of this label are not this run's
    for name, _ in q_list:
        res = send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
        results.append({'name': name, 'sent': rs.sent(res)})
        if not rs.sent(res):
            return {'label': label, 'ok': False, 'prompts': results}
    for name, prompt in e_list:
        try:
            pre = _remote_json(remote, _SOURCE_REMOTE, aged['fixture'], _edit_source(plan))['sha']
        except RuntimeError as error:
            results.append({'name': name, 'sent': False, 'outcome': 'error', 'detail': str(error)})
            return {'label': label, 'ok': False, 'prompts': results}
        res = send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
        if not rs.sent(res):
            results.append({'name': name, 'sent': False})
            return {'label': label, 'ok': False, 'prompts': results}
        sync_res = _wait_remote_edit_sync(
            remote, aged['installId'], {'name': name, 'sha256': prompt['sha256'], 'mark': prompt['mark']},
            fixture=aged['fixture'], source=_edit_source(plan), pre_sha=pre,
            timeout_s=sync_timeout_s, poll_interval_s=poll_interval_s, pause=pause, clock=clock,
        )
        if 'attempt' in sync_res:
            attempts[name] = sync_res['attempt']
            attempts_file.write_text(json.dumps(attempts, indent=1) + '\n', encoding='utf-8')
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
    attempts_file = _attempts_path(record_dir, label)
    attempts = json.loads(attempts_file.read_text(encoding='utf-8')) if attempts_file.is_file() else {}
    revisions = [(attempts.get(name) or {}).get('revision') for name, _ in e_list]
    try:
        data = _remote_json(remote, _COLLECT_REMOTE, aged['installId'], aged['fixture'],
                            json.dumps([p['sha256'] for _, p in q_list]), json.dumps([p['sha256'] for _, p in e_list]),
                            json.dumps(revisions), json.dumps([p['mark'] for _, p in e_list]), _edit_source(plan),
                            json.dumps(fields), json.dumps(rs.AGED_BIND_EVENTS), json.dumps(list(rs.AGED_BIND_FIELDS)),
                            edit_window_s, timeout=180)
    except RuntimeError as error:
        raise RuntimeError('aged_collect failed: %s' % error) from None
    bind = data.pop('bind')
    earlier = _earlier_bytes(record_dir, label)
    edits = []
    for (name, prompt), seen in zip(e_list, bind['intervals']):
        attempt = attempts.get(name) or {}
        revision = attempt.get('revision')
        edits.append({'name': name, 'sha256': prompt['sha256'],
                      'applied': revision is not None if attempt else None,
                      'reused': revision is not None and revision in _known_bytes(earlier, label, name),
                      'intervals': _merge_intervals(attempt.get('intervals'), seen)})
    data['sync'] = {'edits': edits, 'rows': bind['rows'], 'final': bind['final']}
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
