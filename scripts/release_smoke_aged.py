"""Q1 RS-AGED remote prompt generation, sequential sender, collector, and writer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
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

# Shared by the waiter and the collector: the install log rows with a sequence
# number ``seq`` across the rotated generations, the edit card source's bytes,
# the pinned fixture view's head and the source intervals of a revision.
_READ_REMOTE = r'''
import datetime, hashlib, json, os, re, sqlite3, subprocess, sys, time

def install_dir(install_id):
    return os.path.expanduser('~/.local/state/memvane/v2/installs/' + install_id)

def _inode(path):
    try:
        return os.stat(path).st_ino
    except OSError:
        return None

def refused_count(install_id):
    # The product's count of log writes it could not make (events.refused.json beside the
    # log): 0 before the first refusal, None when the counter cannot be read.
    path = install_dir(install_id) + '/events.refused.json'
    if not os.path.lexists(path):
        return 0
    try:
        with open(path, encoding='utf-8') as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    count = value.get('refused') if isinstance(value, dict) else None
    return count if type(count) is int else None

def read_rows(install_id, events, fields):
    # Oldest first: events.jsonl.2, .1, then the live file (the product rotates the live
    # file to .1 and .1 to .2). ``log`` says which generations exist, where each starts,
    # the unparsable lines (a line without its newline is an unfinished write), whether
    # every file was read without a rotation moving one, and the refusal counter.
    base = install_dir(install_id) + '/events.jsonl'
    names = [base + '.2', base + '.1', base]
    for _ in range(3):
        before = [_inode(path) for path in names]
        rows, bad, present, starts, seq, unread = [], [], [], [], 0, False
        for path in names:
            starts.append(seq)
            present.append(os.path.isfile(path))
            if not present[-1]:
                continue
            try:
                with open(path, encoding='utf-8', errors='replace') as handle:
                    for line in handle:
                        try:
                            row = json.loads(line) if line.endswith('\n') else None
                        except ValueError:
                            row = None
                        if not isinstance(row, dict):
                            bad.append(seq)
                        elif events is None or row.get('event') in events:
                            kept = {key: row[key] for key in fields if key in row}
                            kept['seq'] = seq
                            rows.append(kept)
                        seq += 1
            except OSError:
                unread = True
        stable = not unread and [_inode(path) for path in names] == before
        if stable:
            break
    return rows, {'present': present, 'starts': starts, 'bad': bad, 'stable': stable, 'unreadable': unread,
                  'refused': refused_count(install_id)}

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

def open_store(install_id):
    store = install_dir(install_id) + '/store.sqlite'
    if not os.path.isfile(store):
        raise sqlite3.OperationalError('store missing')
    db = sqlite3.connect('file:%s?mode=rw' % store, uri=True)
    db.execute('PRAGMA query_only = ON')
    return db

def git(root, *args):
    out = subprocess.run(['git', '-C', root] + list(args), stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, universal_newlines=True)
    return out.returncode, out.stdout.strip()

# The fixture checkout's view: its worktree row (canonical root) and branch key, as the
# product registers them.
VIEW_SQL = ('SELECT v.view_id FROM views v JOIN worktrees w ON w.worktree_id = v.worktree_id '
            'WHERE w.canonical_root = ? AND v.branch_key = ?')

# The install journal's selection: the install, its scope, its store and the project it serves.
SELECTION_SQL = ('SELECT install_id, scope_id, store_path, store_ino, store_incarnation, project_ino '
                 'FROM selection WHERE id = 1')

def install_identity(install_id, root):
    journal = install_dir(install_id) + '/journal.sqlite'
    if not os.path.isfile(journal):
        raise sqlite3.OperationalError('journal missing')
    db = sqlite3.connect('file:%s?mode=rw' % journal, uri=True)
    try:
        db.execute('PRAGMA query_only = ON')
        rows = db.execute(SELECTION_SQL).fetchall()
    finally:
        db.close()
    if len(rows) != 1:
        raise sqlite3.OperationalError('selection_rows_%d' % len(rows))
    selected, scope, store_path, store_ino, incarnation, project_ino = rows[0]
    store = install_dir(install_id) + '/store.sqlite'
    if selected != install_id:
        raise sqlite3.OperationalError('the journal selects another install')
    if os.path.realpath(store_path) != os.path.realpath(store) or _inode(store) != store_ino:
        raise sqlite3.OperationalError('the selected store is not the install store')
    if _inode(root) != project_ino:
        raise sqlite3.OperationalError('the selection serves another project')
    return {'installId': selected, 'scopeId': scope, 'storeIncarnation': incarnation, 'storeIno': store_ino}

def fixture_view(install_id, fixture):
    # The pin: the install selection, the checkout (root, branch key) and its one view.
    # The waiter compares the whole pin on every observation.
    root = os.path.realpath(os.path.expanduser(fixture))
    code, top = git(root, 'rev-parse', '--show-toplevel')
    if code or not top:
        return {'error': 'not_a_git_checkout'}
    code, branch = git(root, 'symbolic-ref', '--quiet', 'HEAD')
    if code:
        code, head = git(root, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}')
        if code:
            return {'error': 'no_checkout_head'}
        branch = 'detached:' + head
    try:
        install = install_identity(install_id, root)
    except sqlite3.Error as error:
        return {'error': 'install_unproven: %s' % error}
    try:
        db = open_store(install_id)
        try:
            views = [row[0] for row in db.execute(VIEW_SQL, (os.path.realpath(top), branch))]
        finally:
            db.close()
    except sqlite3.Error as error:
        return {'error': 'store_unreadable: %s' % error}
    if len(views) != 1:
        return {'error': 'views_for_the_checkout_%d' % len(views)}
    # The checkout root is compared by its hash: the record never carries the path.
    return {'viewId': views[0], 'branchKey': branch, 'install': install,
            'rootSha': hashlib.sha256(os.path.realpath(top).encode('utf-8')).hexdigest()}

_SOURCE_JOIN = ('FROM s_sources s JOIN s_source_observations o ON o.observation_id = s.observation_id '
                'JOIN s_source_content c ON c.content_id = o.content_id ')
HEAD_SQL = ('SELECT h.ordinal, g.gen_id FROM s_heads h JOIN s_generations g '
            'ON g.view_id = h.view_id AND g.ordinal = h.ordinal WHERE h.view_id = ?')
HEAD_SOURCE_SQL = ('SELECT c.source_sha ' + _SOURCE_JOIN + 'WHERE s.view_id = ? AND s.path = ? '
                   'AND s.gen_from <= ? AND (s.gen_to IS NULL OR s.gen_to > ?)')
# The view's source intervals of these bytes for the path: their first ordinal and, while
# store retention keeps it, the generation that opened them.
INTERVAL_SQL = ('SELECT s.gen_from, g.gen_id ' + _SOURCE_JOIN +
                'LEFT JOIN s_generations g ON g.view_id = s.view_id AND g.ordinal = s.gen_from '
                'WHERE s.view_id = ? AND s.path = ? AND c.source_sha = ? ORDER BY s.gen_from')

def view_head(install_id, view, path):
    # {'ordinal', 'generation', 'sha' (None when the head lacks the path)}; raises when unreadable.
    db = open_store(install_id)
    try:
        heads = db.execute(HEAD_SQL, (view,)).fetchall()
        if len(heads) != 1:
            raise sqlite3.OperationalError('heads_for_the_view_%d' % len(heads))
        ordinal, generation = heads[0]
        shas = [row[0] for row in db.execute(HEAD_SOURCE_SQL, (view, path, ordinal, ordinal))]
        if len(shas) > 1:
            raise sqlite3.OperationalError('head_sources_for_the_path_%d' % len(shas))
        return {'ordinal': ordinal, 'generation': generation, 'sha': shas[0] if shas else None}
    finally:
        db.close()

def intervals_of(install_id, view, path, sha):
    db = open_store(install_id)
    try:
        return [list(row) for row in db.execute(INTERVAL_SQL, (view, path, sha))]
    finally:
        db.close()

def edit_state(install_id, view, fixture, source, mark):
    # The pin, the source bytes, the view head and the intervals of the bytes; each read apart.
    out = {'at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
           'pin': fixture_view(install_id, fixture), 'file': source_state(fixture, source, mark)}
    try:
        out['head'] = view_head(install_id, view, source)
    except sqlite3.Error as error:
        out['head'], out['headError'] = None, str(error)
    try:
        out['intervals'] = intervals_of(install_id, view, source, out['file']['sha']) if out['file']['sha'] else None
    except sqlite3.Error:
        out['intervals'] = None
    return out

def log_span(every, log, edits, sent, bind_events, bind_fields, window, now, refused_at_pin):
    # The last attempt of each edit prompt opens the span; it ends a window after the last
    # one, and the log must have been read after that end. ``gap`` names why the rows
    # cannot show the whole span (None when they can); ``left`` is the seconds until the
    # window ends (None when unknown).
    lasts = [max([i for i, row in enumerate(every) if row.get('event') == 'recall' and row_sha(row) == sha],
                 default=-1) for sha in edits]
    span, gap, left = [], None, None
    if not log['stable']:
        gap = ('a log file could not be read' if log.get('unreadable')
               else 'a rotation moved a log file while it was read')
    elif refused_at_pin is None or log.get('refused') is None:
        gap = 'the product log refusal count is unknown'
    elif log['refused'] != refused_at_pin:
        gap = 'the product refused log writes after the pin (%s -> %s)' % (refused_at_pin, log['refused'])
    elif any(was_sent and last < 0 for was_sent, last in zip(sent, lasts)):
        gap = 'a sent edit has no prompt row in the log'
    if max(lasts, default=-1) < 0:
        return span, gap or 'no edit prompt row in the log', left
    first, top = min(i for i in lasts if i >= 0), max(lasts)
    start_seq = every[first]['seq']
    holder = max(i for i, at in enumerate(log['starts']) if at <= start_seq and log['present'][i])
    end_at = parse_ts(every[top].get('ts'))
    if end_at is not None:
        left = max(0.0, end_at + window - now)
    tail = []
    for row in every[first:]:
        at = parse_ts(row.get('ts'))
        if end_at is not None and at is not None and at - end_at > window:
            break
        tail.append(row)
        if row.get('event') in bind_events:
            span.append({key: row[key] for key in bind_fields + ['seq'] if key in row})
    if gap is None and end_at is None:
        gap = 'the last edit prompt row has no time'
    elif gap is None and left > 0:
        gap = 'the observation window has not ended'
    elif gap is None and not all(log['present'][holder:]):
        gap = 'a log generation after the span start is missing'
    elif gap is None and any(seq >= start_seq for seq in log['bad']):
        gap = 'unparsable or unfinished log lines after the span start'
    elif gap is None and any(row.get('dropped') for row in tail):
        gap = 'the product dropped log lines in the span'
    return span, gap, left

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

_VIEW_REMOTE = _READ_REMOTE + r'''
install_id, fixture = sys.argv[1:3]
print(json.dumps(dict(fixture_view(install_id, fixture), refused=refused_count(install_id))))
'''

_EDIT_STATE_REMOTE = _READ_REMOTE + r'''
install_id, view, fixture, source, mark = sys.argv[1:6]
print(json.dumps(edit_state(install_id, view, fixture, source, mark)))
'''

_COLLECT_REMOTE = _READ_REMOTE + r'''
(install_id, project, question_raw, edit_raw, sent_raw, revisions_raw, view, source, fields_raw, events_raw,
 bind_fields_raw, window_raw, refused_raw) = sys.argv[1:14]
questions, edits, sent = set(json.loads(question_raw)), json.loads(edit_raw), json.loads(sent_raw)
fields, bind_events, bind_fields = json.loads(fields_raw), set(json.loads(events_raw)), json.loads(bind_fields_raw)
window, refused_at_pin = float(window_raw), json.loads(refused_raw)
every, log = read_rows(install_id, None, sorted(set(fields) | set(bind_fields) | {'dropped'}))
span, gap, left = log_span(every, log, edits, sent, bind_events, bind_fields, window, time.time(),
                           refused_at_pin if type(refused_at_pin) is int else None)
picked = [{key: row[key] for key in fields if key in row} for row in every
          if (row.get('event') == 'recall' and row_sha(row) in questions)]
picked += [{key: row[key] for key in fields if key in row} for row in span
           if row.get('event') in ('wake.sync', 'index.publish')]
# Reference only: the intervals of each recorded revision in the pinned view.
intervals = []
for sha in json.loads(revisions_raw):
    try:
        intervals.append(intervals_of(install_id, view, source, sha) if sha and view else None)
    except sqlite3.Error:
        intervals.append(None)
# The reader record's project_node is [device, inode]; anything else leaves both null
# and names the reason in storedError.
stored, stored_error = None, None
journal = install_dir(install_id) + '/journal.sqlite'
try:
    if not os.path.isfile(journal):
        raise FileNotFoundError('no journal.sqlite')
    db = sqlite3.connect('file:%s?mode=rw' % journal, uri=True)
    try:
        db.execute('PRAGMA query_only = ON')
        found = db.execute('select record from reader where id=1').fetchone()
    finally:
        db.close()
    if found is None:
        raise LookupError('no reader record')
    node = json.loads(found[0]).get('project_node')
    if not (isinstance(node, list) and len(node) == 2 and all(type(part) is int for part in node)):
        raise ValueError('project_node is not a [device, inode] pair: %r' % (node,))
    stored = node
except (OSError, sqlite3.Error, LookupError, ValueError, TypeError, AttributeError) as error:
    stored_error = ('%s: %s' % (type(error).__name__, error))[:200]
live = os.stat(os.path.expanduser(project))
print(json.dumps({
    'rows': picked,
    'bind': {'rows': span, 'log': {'complete': gap is None, 'reason': gap}, 'intervals': intervals,
             'windowLeft': left},
    'storedDev': stored[0] if stored else None,
    'storedIno': stored[1] if stored else None,
    'storedError': stored_error,
    'liveDev': live.st_dev,
    'liveIno': live.st_ino,
}))
'''


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _edit_paragraph(mark, source, number):
    return (
        '장기 설치 점검 메모 %s: 이 문단은 aged 설치의 %s 파일 %d번째 편집 색인 확인을 위한 가상의 문장이다. '
        % (mark, source, number)
        + '점검 항목은 수조 위치, 여과기 교체 주기, 담당 순번, 기록 양식, 보관 기한의 다섯 가지이고 '
        '각 항목은 가상의 운영 기록에서 한 줄씩 차지한다. 이 메모는 어떤 실제 문서의 내용도 아니며 '
        '업데이트 전후의 편집 색인과 sync 시간을 비교하는 데만 쓰인다. 문단의 끝에는 같은 표식을 한 번 더 적는다: %s.' % mark
    )


def _edit_prompt(source, slug, label, number, attempt):
    """One edit prompt whose paragraph carries the attempt id, the source path and the edit number.

    The mark is new to every attempt, so the bytes the edit leaves were never published before."""
    mark = 'AGED%sE%dT%s' % (label, number, attempt)
    text = (
        'Edit 도구로 %s 파일 맨 끝에 다음 문단을 그대로 추가해 줘. 셸 명령은 쓰지 말고 다른 파일은 건드리지 마. 문단: %s'
        % (source, _edit_paragraph(mark, source, number))
    )
    return {'text': text, 'mark': mark, 'card': slug, 'attempt': attempt}


def _build_label_prompts(cards, label, edits, attempt):
    prompts = {}
    for number, index in enumerate(QUESTION_CARDS, 1):
        token = cards[index]['token']
        text = NO_TOOLS + '[aged %s] 확인 토큰 %s이 적힌 문서는 무엇에 관한 문서야?' % (label, token)
        prompts['%s-Q%d' % (label, number)] = {'text': text, 'mark': token, 'card': cards[index]['slug']}
    for number in range(1, edits + 1):
        prompts['%s-E%d' % (label, number)] = _edit_prompt(
            cards[EDIT_CARD]['source'], cards[EDIT_CARD]['slug'], label, number, attempt)
    return prompts


def _store_prompts(record_dir, plan, prompts):
    for name, prompt in prompts.items():
        if '\n' in prompt['text'] or '\r' in prompt['text']:
            raise ValueError('a prompt must be a single line')
        prompt.update(sha256=_sha256(prompt['text']), chars=len(prompt['text']))
        existing = plan['prompts'].get(name)
        # An edit prompt is rewritten for every attempt; a question prompt never changes.
        if existing and existing['sha256'] != prompt['sha256'] and 'attempt' not in prompt:
            raise ValueError('%s already differs in plan.json' % name)
        plan['prompts'][name] = prompt
        (record_dir / ('prompt-%s.txt' % name)).write_text(prompt['text'], encoding='utf-8')
    (record_dir / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


def aged_prompts(record, label, *, edits=DEFAULT_EDITS):
    """Add Q1 RS-AGED question and edit prompts for one label to plan.json."""
    if not _LABEL_RE.fullmatch(label):
        raise ValueError('label must be 2-12 of A-Z 0-9')
    if edits < 1:
        raise ValueError('edits must be >= 1')
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    prompts = _build_label_prompts(plan['cards'], label, edits, secrets.token_hex(4))
    _store_prompts(record_dir, plan, prompts)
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


def _opened_by(intervals, ordinal):
    """Whether the bytes already had a source interval in the view at ``ordinal``."""
    return any(isinstance(item, list) and len(item) == 2 and isinstance(item[0], int) and item[0] <= ordinal
               for item in intervals or ())


def _pin_state(observed, pin):
    """``None`` when an observation's pin equals the run's, ``unobservable`` when it could not be read,
    otherwise ``pin_changed`` (another install selection, store, checkout, branch or view)."""
    if not isinstance(observed, dict) or 'error' in observed:
        return 'unobservable'
    return None if observed == pin else 'pin_changed'


def _wait_remote_edit_sync(remote, install_id, edit, *, view, pin, fixture, source, pre, timeout_s=EDIT_WINDOW_S,
                           poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic):
    """Poll the edit source and the pinned view's head until that head holds this attempt's bytes.

    ``pre`` is the observation right before the edit prompt was sent (source
    bytes and the view head). The attempt's revision is the new bytes holding
    its mark. Its ``arrival`` (view, generation, ordinal, time) is recorded
    the first time the view head holds the revision at an ordinal after the
    one before the edit, with every observation's pin (install selection,
    store, checkout, branch, view) equal to the run's ``pin``; no log row
    settles the wait and no other view's head counts. ``state``: ``arrived``,
    ``already_in_store`` (the bytes were in the view before the edit),
    ``pin_changed``, ``out_of_order`` (the head went back before the edit's
    starting point), ``timeout`` (applied, never reached the head),
    ``no_edit`` (no new marked bytes) or ``unobservable`` (the pin, the
    source or the head could not be read).
    """
    deadline = clock() + timeout_s
    while True:
        try:
            data = _remote_json(remote, _EDIT_STATE_REMOTE, install_id, view, fixture, source, edit['mark'])
        except RuntimeError as error:
            data = {'error': str(error)}
        pinned = _pin_state(data.get('pin'), pin) if 'error' not in data else 'unobservable'
        file = data.get('file') or {}
        revision = file.get('sha') if file.get('marked') and file.get('sha') not in (None, pre['sha']) else None
        attempt = {'pre': pre, 'revision': revision,
                   'intervals': data.get('intervals') if revision else None}
        head = data.get('head') if pinned is None else None
        if pinned == 'pin_changed':
            return {'settled': False, 'outcome': 'blocked', 'state': 'pin_changed',
                    'attempt': dict(attempt, pinSeen=data.get('pin'))}
        if head and head['ordinal'] < pre['head']['ordinal']:
            return {'settled': False, 'outcome': 'blocked', 'state': 'out_of_order', 'attempt': attempt}
        if pinned is None and revision is not None and (
                revision == pre['head']['sha'] or _opened_by(data.get('intervals'), pre['head']['ordinal'])):
            return {'settled': False, 'outcome': 'blocked', 'state': 'already_in_store', 'attempt': attempt}
        if revision is not None and head and head['sha'] == revision:
            if head['ordinal'] <= pre['head']['ordinal']:
                return {'settled': False, 'outcome': 'blocked', 'state': 'out_of_order', 'attempt': attempt}
            attempt['arrival'] = {'view': view, 'generation': head['generation'], 'ordinal': head['ordinal'],
                                  'at': data['at']}
            return {'settled': True, 'outcome': 'indexed', 'state': 'arrived', 'attempt': attempt}
        if clock() >= deadline:
            state = ('unobservable' if pinned or file.get('sha') is None or head is None
                     else 'no_edit' if revision is None else 'timeout')
            return {'settled': False, 'outcome': 'timeout', 'state': state, 'attempt': attempt}
        pause(poll_interval_s)


def _attempts_path(record_dir, label):
    return record_dir / ('aged-%s-attempts.json' % label)


def _read_attempts(path):
    """``{'attempt', 'view', 'edits'}`` of one attempts file; raises on a damaged file."""
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or not isinstance(data.get('edits'), dict):
        raise ValueError('%s is not an attempts record' % path.name)
    return data


def _earlier_bytes(record_dir, label):
    """``[(label, name, pre, revision)]`` of every recorded attempt in the record directory."""
    out = []
    for path in sorted(Path(record_dir).glob('aged-*-attempts.json')):
        other = path.name[len('aged-'):-len('-attempts.json')]
        for name, attempt in _read_attempts(path)['edits'].items():
            if isinstance(attempt, dict):
                out.append((other, name, (attempt.get('pre') or {}).get('sha'), attempt.get('revision')))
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
    """The source intervals the waiter saw and the collector sees, by first ordinal; None when neither read.

    Raises ValueError on an interval that is not ``[ordinal, generation or None]``."""
    if seen is None and now is None:
        return None
    merged = {}
    for item in list(seen or ()) + list(now or ()):
        if not (isinstance(item, list) and len(item) == 2 and type(item[0]) is int
                and (item[1] is None or isinstance(item[1], str))):
            raise ValueError('not a source interval: %r' % (item,))
        ordinal, generation = item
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


def _new_attempt(record_dir, plan, label, e_list):
    """Rewrite the label's edit prompts with a fresh attempt id; returns the id and the new edit list."""
    attempt = secrets.token_hex(4)
    card = plan['cards'][EDIT_CARD]
    prompts = {name: _edit_prompt(card['source'], card['slug'], label, number or 1, attempt)
               for number, (name, _) in enumerate(e_list, 1)}
    _store_prompts(record_dir, plan, prompts)
    return attempt, [(name, plan['prompts'][name]) for name, _ in e_list]


def _run_edit(remote, record_dir, aged, source, pin, attempt_id, name, prompt, *, send, screen, pause,
              sync_timeout_s, poll_interval_s, clock, send_kwargs):
    """``(result row, attempt record)`` of one edit: observe, send, wait for the pinned view's head.

    Every record names the attempt id, the prompt SHA and the mark it was made for."""
    from scripts import release_smoke as rs
    own = {'attempt': attempt_id, 'promptSha256': prompt['sha256'], 'mark': prompt['mark']}
    view = pin['viewId']
    try:
        pre = _remote_json(remote, _EDIT_STATE_REMOTE, aged['installId'], view, aged['fixture'], source,
                           prompt['mark'])
    except RuntimeError as error:
        return ({'name': name, 'sent': False, 'outcome': 'error', 'detail': str(error)},
                dict(own, state='unobservable'))
    pinned = _pin_state(pre.get('pin'), pin)
    if pinned:
        return {'name': name, 'sent': False, 'outcome': 'blocked'}, dict(own, state=pinned, pinSeen=pre.get('pin'))
    if pre['file']['sha'] is None or pre['head'] is None:
        return {'name': name, 'sent': False, 'outcome': 'blocked'}, dict(own, state='unobservable')
    pre = {'sha': pre['file']['sha'], 'head': pre['head'], 'at': pre['at'], 'marked': pre['file']['marked']}
    if pre['marked']:
        return {'name': name, 'sent': False, 'outcome': 'blocked'}, dict(own, state='mark_present', pre=pre)
    res = send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
    if not rs.sent(res):
        return {'name': name, 'sent': False}, dict(own, state='not_sent', pre=pre)
    sync_res = _wait_remote_edit_sync(
        remote, aged['installId'], {'name': name, 'mark': prompt['mark']}, view=view, pin=pin,
        fixture=aged['fixture'], source=source, pre=pre, timeout_s=sync_timeout_s,
        poll_interval_s=poll_interval_s, pause=pause, clock=clock)
    return {'name': name, 'sent': True, **sync_res}, dict(own, state=sync_res['state'], **sync_res['attempt'])


def aged_run_label(remote, record, label, *, screen=DEFAULT_SCREEN, sync_timeout_s=EDIT_WINDOW_S,
                   poll_interval_s=2.0, pause=time.sleep, clock=time.monotonic, send=None, **send_kwargs):
    """Send all Q1 prompts for one label in order, each edit after the previous one reached the head.

    The edit prompts get a fresh attempt id, and the fixture checkout's view is
    pinned first. ``AGED/aged-<LABEL>-attempts.json`` keeps ``attempt``, the
    ``pin`` (install selection, store, checkout, branch and view), ``view``
    (None with ``viewError`` when it cannot be pinned), the product's log
    refusal count at the pin and per edit the attempt id, prompt SHA and mark
    it was made for, its observation before the prompt, its revision and its
    arrival. ``send``
    replaces ``aged_send`` (same arguments and result) for a caller that drives
    the session itself.
    """
    from scripts import release_smoke as rs
    send = send or aged_send
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    attempt_id, e_list = _new_attempt(record_dir, plan, label, e_list)
    attempts_file = _attempts_path(record_dir, label)
    try:
        pinned = _remote_json(remote, _VIEW_REMOTE, aged['installId'], aged['fixture'])
    except RuntimeError as error:
        pinned = {'error': str(error)}
    refused = pinned.pop('refused', None)
    record = {'attempt': attempt_id, 'view': None if 'error' in pinned else pinned.get('viewId'),
              'pin': None if 'error' in pinned else pinned, 'refusedAtPin': refused, 'edits': {}}
    if 'error' in pinned or record['view'] is None:
        record['viewError'] = pinned.get('error') or 'no view id'
    attempts_file.write_text(json.dumps(record, indent=1) + '\n', encoding='utf-8')
    results = []
    if record['view'] is None:
        return {'label': label, 'ok': False, 'prompts': results, 'viewError': record['viewError']}
    for name, _ in q_list:
        res = send(remote, record_dir, name, screen=screen, pause=pause, **send_kwargs)
        results.append({'name': name, 'sent': rs.sent(res)})
        if not rs.sent(res):
            return {'label': label, 'ok': False, 'prompts': results}
    for name, prompt in e_list:
        row, attempt = _run_edit(remote, record_dir, aged, _edit_source(plan), record['pin'], attempt_id, name,
                                 prompt, send=send, screen=screen, pause=pause, sync_timeout_s=sync_timeout_s,
                                 poll_interval_s=poll_interval_s, clock=clock, send_kwargs=send_kwargs)
        record['edits'][name] = attempt
        attempts_file.write_text(json.dumps(record, indent=1) + '\n', encoding='utf-8')
        results.append(row)
        if attempt['state'] != 'arrived':
            return {'label': label, 'ok': False, 'prompts': results}
    return {'label': label, 'ok': True, 'prompts': results}


def _reference_edits(record_dir, label, e_list, edits, seen):
    """The ``bind_edit_samples`` input; a damaged earlier record makes ``reused`` unknown (None)."""
    try:
        earlier, error = _earlier_bytes(record_dir, label), None
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        earlier, error = None, '%s: %s' % (type(exc).__name__, exc)
    out, faults = [], []
    for (name, prompt), now in zip(e_list, seen):
        attempt = edits.get(name)
        revision = attempt.get('revision') if isinstance(attempt, dict) else None
        try:
            intervals = _merge_intervals((attempt or {}).get('intervals'), now)
        except (ValueError, TypeError, AttributeError) as exc:
            intervals = 'invalid'  # bind_edit_samples leaves it out
            faults.append('%s intervals: %s' % (name, exc))
        out.append({'name': name, 'sha256': prompt['sha256'],
                    'applied': None if attempt is None else revision is not None,
                    'reused': None if earlier is None else
                    revision is not None and revision in _known_bytes(earlier, label, name),
                    'intervals': intervals})
    return out, '; '.join(([error] if error else []) + faults)[:400] or None


def _own_edit(edit, prompt, attempt):
    """Whether an attempts-file edit record was made for this plan prompt in this attempt."""
    return (isinstance(edit, dict) and isinstance(attempt, str) and prompt.get('attempt') == attempt
            and edit.get('attempt') == attempt and edit.get('promptSha256') == prompt['sha256']
            and edit.get('mark') == prompt['mark'])


def _plan_edits(attempts, e_list):
    """The attempts file's edit records matched one by one to the plan's edit prompts.

    A record made for another attempt, prompt or mark becomes
    ``attempt_mismatch`` (its own state kept as ``recordedState``); a plan
    edit without a record is ``not_reached``. Returns the matched records and
    the recorded names that are not plan edits."""
    edits, attempt = attempts.get('edits') or {}, attempts.get('attempt')
    out = []
    for name, prompt in e_list:
        edit = edits.get(name)
        entry = ({'state': 'not_reached'} if edit is None else dict(edit) if _own_edit(edit, prompt, attempt)
                 else {'state': 'attempt_mismatch', 'recordedState': edit.get('state') if isinstance(edit, dict)
                       else None, 'recordedAttempt': edit.get('attempt') if isinstance(edit, dict) else None})
        out.append(dict(entry, name=name, sha256=prompt['sha256'], planAttempt=prompt.get('attempt')))
    return out, sorted(set(edits) - {name for name, _ in e_list})


def aged_collect(remote, record, label, *, event_fields=None, edit_window_s=EDIT_WINDOW_S, pause=time.sleep):
    """Collect Q1 RS-AGED rows, the edit records, the log span check and journal/live device numbers.

    The log is read after the observation window of the last edit prompt
    ends: while it is open, the collector waits for it once more."""
    from scripts import release_smoke as rs
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    q_list, e_list = _label_prompt_groups(plan, label)
    fields = list(event_fields if event_fields is not None else rs.EVENT_FIELDS)
    attempts_file = _attempts_path(record_dir, label)
    try:
        attempts = _read_attempts(attempts_file)
    except (OSError, ValueError) as exc:
        attempts = {'attempt': None, 'view': None, 'edits': {}, 'viewError': 'attempts unreadable: %s' % exc}
    matched, unplanned = _plan_edits(attempts, e_list)
    own = {edit['name']: edit for edit in matched if edit['state'] not in ('not_reached', 'attempt_mismatch')}
    sent = [name in own and own[name]['state'] not in ('not_sent', 'unobservable', 'pin_changed')
            and 'pre' in own[name] for name, _ in e_list]
    revisions = [(own.get(name) or {}).get('revision') for name, _ in e_list]
    refused = attempts.get('refusedAtPin')
    for tries in (1, 2):
        try:
            data = _remote_json(remote, _COLLECT_REMOTE, aged['installId'], aged['fixture'],
                                json.dumps([p['sha256'] for _, p in q_list]),
                                json.dumps([p['sha256'] for _, p in e_list]),
                                json.dumps(sent), json.dumps(revisions), attempts.get('view') or '',
                                _edit_source(plan), json.dumps(fields), json.dumps(rs.AGED_BIND_EVENTS),
                                json.dumps(list(rs.AGED_BIND_FIELDS)), edit_window_s,
                                json.dumps(refused if type(refused) is int else None), timeout=180)
        except RuntimeError as error:
            raise RuntimeError('aged_collect failed: %s' % error) from None
        left = data['bind'].get('windowLeft')
        if tries == 2 or not (type(left) in (int, float) and left > 0):
            break
        pause(left + 1)
    bind = data.pop('bind')
    try:
        reference, reference_error = _reference_edits(record_dir, label, e_list, own, bind['intervals'])
    except Exception as exc:  # noqa: BLE001 - a reference value never stops the collection
        reference, reference_error = [], ('%s: %s' % (type(exc).__name__, exc))[:400]
    data['sync'] = {
        'attempt': attempts.get('attempt'), 'view': attempts.get('view'), 'viewError': attempts.get('viewError'),
        'pin': attempts.get('pin'), 'edits': matched, 'unplanned': unplanned,
        'rows': bind['rows'], 'log': bind['log'],
        'reference': {'edits': reference, 'error': reference_error},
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
    # Replaced whole: a reader (Q2's ``verdict``) never sees a partly written file.
    partial = target / ('aged.json.%d.tmp' % os.getpid())
    partial.write_text(json.dumps(aged, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    os.replace(str(partial), str(target / 'aged.json'))
    return target / 'aged.json'


# The disk image volumes of the AGED fixture on the smoke account: the fixture
# image ``<name>`` and the spacer ``<name>spacer``, each with its mount point
# ``<images>/<name>`` beside ``<images>/<name>.sparseimage``. A mount point is
# ``attached`` when hdiutil lists that image there and the mount point's device
# is that image's disk node, ``detached`` when hdiutil does not list the image
# and the mount point is a directory on its parent's device, and ``unknown``
# (with the reason) in every other case: nothing is attached, detached or moved
# from an unknown state.
_SCREEN_DEFS = r'''
def screen_sessions(screen):
    """The pids of the screen sessions named ``screen``; raises when ``screen -ls`` cannot be read."""
    try:
        done = subprocess.run(['screen', '-ls'], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('screen -ls failed: %s' % error)
    # screen -ls exits 1 with and without sessions: its output says which.
    if re.search(r'^No Sockets found', done.stdout, re.M):
        return []
    if not re.search(r'^\d+ Sockets? in ', done.stdout, re.M):
        raise RuntimeError('screen -ls unreadable: %s' % (done.stdout + done.stderr).strip()[:120])
    return [int(pid) for pid in re.findall(r'^\s+(\d+)\.%s\s' % re.escape(screen), done.stdout, re.M)]
'''

_VOLUME_DEFS = r'''
import hashlib, json, os, plistlib, re, shutil, stat, subprocess, sys

def hdiutil(*args):
    done = subprocess.run(['hdiutil'] + list(args), capture_output=True)
    return done.returncode, done.stdout, done.stderr.decode('utf-8', 'replace')

def mount_dev(path):
    return os.stat(path).st_dev

def node_rdev(entry):
    return os.stat(entry).st_rdev

def same(path, other):
    return isinstance(path, str) and os.path.realpath(path) == os.path.realpath(other)

def copy_tree(source, target):
    shutil.copytree(source, target, symlinks=True)

def same_node(path, other):
    try:
        one, two = os.stat(path), os.stat(other)
    except OSError:
        return False
    return (one.st_dev, one.st_ino) == (two.st_dev, two.st_ino)

def listed_images():
    code, out, err = hdiutil('info', '-plist')
    if code:
        raise RuntimeError('hdiutil info failed: ' + err.strip()[:120])
    images = plistlib.loads(out).get('images')
    if not isinstance(images, list):
        raise ValueError('hdiutil info lists no images array')
    return images

def state(image, mount):
    """The volume's state; ``attached`` carries its device and the image's whole-disk node."""
    try:
        mine = [entry for entry in listed_images() if same(entry.get('image-path'), image)]
        here, parent = mount_dev(mount), mount_dev(os.path.dirname(mount))
    except (OSError, RuntimeError, ValueError, AttributeError) as error:
        return {'state': 'unknown', 'reason': ('%s: %s' % (type(error).__name__, error))[:200]}
    if not mine:
        if here != parent:
            return {'state': 'unknown', 'reason': 'another volume is mounted at the mount point'}
        return {'state': 'detached'}
    points = [(part.get('mount-point'), part.get('dev-entry')) for entry in mine
              for part in entry.get('system-entities') or [] if part.get('mount-point')]
    if len(mine) != 1 or len(points) != 1 or not same(points[0][0], mount):
        return {'state': 'unknown', 'reason': 'the image is attached at %s' % [point for point, _ in points]}
    # hdiutil lists the image's own disk first; detaching it detaches the volumes on it.
    nodes = [part.get('dev-entry') for part in mine[0].get('system-entities') or []]
    if not (nodes and isinstance(nodes[0], str) and re.fullmatch(r'/dev/disk\d+', nodes[0])):
        return {'state': 'unknown', 'reason': 'the image lists no whole-disk node: %s' % nodes[:2]}
    try:
        owned = here != parent and node_rdev(points[0][1]) == here
    except (OSError, TypeError) as error:
        return {'state': 'unknown', 'reason': 'disk node unreadable: %s' % error}
    if not owned:
        return {'state': 'unknown', 'reason': 'the mount point does not show the image volume'}
    return {'state': 'attached', 'dev': here, 'node': nodes[0]}

def tree_digest(root):
    """Every path under ``root`` with its kind and content hash (a symlink by its target)."""
    found = {}
    for top, dirs, files in os.walk(root):
        dirs.sort()
        for name in dirs + sorted(files):
            path = os.path.join(top, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                found[rel] = 'link:' + os.readlink(path)
            elif os.path.isdir(path):
                found[rel] = 'dir'
            else:
                with open(path, 'rb') as handle:
                    found[rel] = 'file:' + hashlib.sha256(handle.read()).hexdigest()
    return found
''' + _SCREEN_DEFS

_VOLUME_MAIN = r'''
images, name, steps, screen = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]
names = {'fixture': name, 'spacer': name + 'spacer'}
# This run's own name: a stopped copy removes only the temporary copy of its own run.
RUN = os.urandom(6).hex()

def paths(which):
    return os.path.join(images, names[which] + '.sparseimage'), os.path.join(images, names[which])

def change(which, want):
    image, mount = paths(which)
    now = state(image, mount)
    if now['state'] == want:
        return None
    if now['state'] == 'unknown':
        return {'reason': 'unknown', 'detail': now['reason']}
    if want == 'attached':
        code, _out, err = hdiutil('attach', '-nobrowse', '-mountpoint', mount, image)
    else:
        try:
            running = screen_sessions(screen)
        except RuntimeError as error:
            return {'reason': 'blocked', 'detail': str(error)[:200]}
        if running:
            return {'reason': 'session', 'detail': 'the %s screen session is running' % screen}
        # Read again right before the detach, and detach the disk node read: the volume at the
        # mount point may have changed since the first read.
        again = state(image, mount)
        if again != now:
            return {'reason': 'unknown', 'detail': 'the volume changed before the detach: %s' % again}
        code, _out, err = hdiutil('detach', again['node'])
    if state(image, mount)['state'] == want:
        return None
    # hdiutil words the error in the account's language; its exit code 16 is EBUSY.
    busy = code == 16
    return {'reason': 'busy' if busy else 'failed', 'detail': err.strip()[:200]}

def made_path(image):
    return image + '.aged-made'

GUIDE = 'Check these paths, clean them up yourself, then run aged-volume --action create again.'

def leftover(reason, detail, found):
    """A stop that leaves every path as it is: the operator reads ``paths`` and cleans them up."""
    return {'reason': reason, 'detail': detail[:200], 'paths': found, 'guide': GUIDE}

def made_by(image, token):
    """True when this record's create finished ``image``: its made record names the token and the image's inode."""
    try:
        with open(made_path(image)) as handle:
            made = json.load(handle)
        found = os.lstat(image)
    except (OSError, ValueError):
        return False
    return (isinstance(made, dict) and made.get('token') == token and made.get('ino') == found.st_ino
            and stat.S_ISREG(found.st_mode))

def create(token):
    """Create both images. The owner file reserves an image's name for this record's token before the image is
    made; an image whose made record (written once ``hdiutil create`` succeeded) names the token and its inode
    is reused. Any other image or made record at the name stops the run: create removes nothing."""
    for which in ('fixture', 'spacer'):
        image, mount = paths(which)
        owner = image + '.aged-owner'
        if os.path.lexists(owner):
            with open(owner) as found:
                if found.read().strip() != token:
                    return {'reason': 'failed', 'detail': '%s belongs to another record' % image}
        else:
            if os.path.lexists(image):
                return {'reason': 'failed', 'detail': '%s exists and this record did not create it' % image}
            try:
                handle = os.open(owner, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return {'reason': 'failed', 'detail': '%s was reserved by another run' % image}
            os.write(handle, token.encode() + b'\n')
            os.close(handle)
        os.makedirs(mount, exist_ok=True)
        if made_by(image, token):
            continue
        found = [path for path in (image, made_path(image)) if os.path.lexists(path)]
        if found:
            # A create that stopped (a partial image) or an image put there since: only the operator can tell.
            return leftover('leftover', '%s is not an image this record\'s create is known to have made' % image,
                            found)
        size = '64m' if which == 'fixture' else '8m'
        code, _out, err = hdiutil('create', '-size', size, '-type', 'SPARSE', '-fs', 'APFS',
                                  '-volname', names[which], image)
        if code:
            return {'reason': 'failed', 'detail': err.strip()[:200]}
        partial = made_path(image) + '.' + RUN
        with open(partial, 'w') as out:
            json.dump({'token': token, 'ino': os.lstat(image).st_ino, 'size': os.lstat(image).st_size}, out)
        os.replace(partial, made_path(image))
    return None

def move(shipped, token):
    """Copy the shipped fixture onto the attached volume, prove the copy, rename it in place, and keep the
    source under the name ``.fixture-moved-<token>`` beside it. A resumed run finishes only when the volume
    fixture and that kept source are present and the same; any other set of paths stops it unchanged."""
    image, mount = paths('fixture')
    now = state(image, mount)
    if now['state'] != 'attached':
        return {'reason': 'unknown' if now['state'] == 'unknown' else 'detached', 'detail': now.get('reason', '')}
    source, target = os.path.expanduser(shipped), os.path.join(mount, 'fixture')
    kept = os.path.join(os.path.dirname(source), '.fixture-moved-' + token)
    dropped = os.path.join(os.path.dirname(source), '.fixture-dropped-' + token)
    for path in (source, kept, dropped):
        if os.path.lexists(path) and (same(path, target) or same_node(path, target)):
            return leftover('overlap', '%s is the volume fixture %s' % (path, target), [path, target])
    found = [path for path in (source, kept, dropped, target) if os.path.lexists(path)]
    if found == [kept, target] and os.path.isdir(kept) and os.path.isdir(target):
        if tree_digest(target) == tree_digest(kept):
            return None
        return leftover('leftover', '%s and %s differ' % (kept, target), found)
    if found != [source] or not os.path.isdir(source):
        return leftover('leftover', 'the move expects only the shipped fixture %s and found %s'
                        % (source, found), found)
    temp = os.path.join(mount, '.fixture-' + RUN)
    try:
        os.mkdir(temp)
        copy = os.path.join(temp, 'fixture')
        copy_tree(source, copy)
        if mount_dev(copy) != now['dev'] or state(image, mount) != now:
            raise OSError('the fixture volume changed during the copy')
        if tree_digest(copy) != tree_digest(source):
            raise OSError('the copy differs from %s' % source)
        os.rename(copy, target)
        os.rmdir(temp)
    except (OSError, shutil.Error) as error:
        # Only this run's own temporary copy goes; the source is untouched.
        shutil.rmtree(temp, ignore_errors=True)
        return {'reason': 'failed', 'detail': ('copy: %s' % error)[:200]}
    try:
        os.rename(source, kept)
    except OSError as error:
        return leftover('leftover', ('keep: %s' % error)[:200], [source, target])
    return None

stopped = None
for step in steps:
    if step[0] == 'create':
        stopped = create(step[1])
    elif step[0] == 'move':
        stopped = move(step[1], step[2])
    else:
        stopped = change(step[1], step[0])
    if stopped:
        stopped = dict(stopped, step=step)
        break
print(json.dumps({'ok': stopped is None, 'stopped': stopped,
                  'fixture': state(*paths('fixture')), 'spacer': state(*paths('spacer')),
                  'fixturePath': os.path.join(paths('fixture')[1], 'fixture')}))
'''

VOLUME_ACTIONS = ('create', 'age', 'attach', 'state')
_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}')
# The commit the AGED install's bundle was last proven to be (aged-bundle PASS).
INSTALL_RECORD = 'aged-install.json'


def _write_json(path, value):
    """Replace ``path`` whole: a run cut mid-write leaves the previous record."""
    path = Path(path)
    partial = path.with_name('%s.%d.tmp' % (path.name, os.getpid()))
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    os.replace(str(partial), str(path))


def _volume_path(record_dir):
    return Path(record_dir) / 'aged-volume.json'


def _volume_steps(action, record_dir, volume, current):
    """The steps of ``action`` and the record to keep; ``current`` is the remote state (``age`` only)."""
    if action == 'create':
        plan = json.loads((Path(record_dir) / 'plan.json').read_text(encoding='utf-8'))
        if not plan.get('shipped'):
            raise ValueError('plan.json holds no shipped fixture: run prepare first')
        # The shipped path is pinned before the first move: plan.json names the volume fixture once the
        # move is done, and a run cut before it records ``created`` must not take that as the source.
        if not volume.get('source'):
            volume = dict(volume, source=plan['remoteFixture'])
        return [['create', volume['token']], ['attached', 'fixture'],
                ['move', volume['source'], volume['token']]], volume
    if action == 'attach':
        return [['attached', 'spacer'], ['attached', 'fixture']], volume
    if action == 'state':
        return [], volume
    spacer = volume.get('agingSpacer')
    if spacer is None:
        spacer = 'detached' if current['spacer']['state'] == 'attached' else 'attached'
        volume = dict(volume, agingSpacer=spacer)
    return [['detached', 'fixture'], [spacer, 'spacer'], ['attached', 'fixture']], volume


def _volume_record(path, action, images, name):
    """The volume record ``action`` may run with; a first ``create`` writes it with a new token."""
    if path.is_file():
        volume = json.loads(path.read_text(encoding='utf-8'))
        if action == 'create' and volume.get('created'):
            raise ValueError('%s already names created volumes' % path.name)
        if action in ('age', 'attach') and not volume.get('created'):
            raise ValueError('%s names volumes that create did not finish' % path.name)
        return volume
    if action != 'create':
        raise ValueError('no %s: run aged-volume --action create first' % path.name)
    if not (images and os.path.isabs(images) and name and _NAME_RE.fullmatch(name)):
        raise ValueError('create needs an absolute --images and a --name of letters, digits, - and _')
    volume = {'images': images, 'name': name, 'token': secrets.token_hex(8), 'created': False}
    _write_json(path, volume)
    return volume


def aged_volume(remote, record, action, *, images=None, name=None, screen=DEFAULT_SCREEN, probe=''):
    """Create, age or attach the AGED fixture's disk image volumes, or read their state.

    ``create`` keeps ``images``, ``name``, a token of its own and the
    shipped fixture's path (``source``) in ``AGED/aged-volume.json``; it
    refuses an image it did not create (the image's ``.aged-owner`` file
    names the token), reuses only an image whose ``.aged-made`` record names
    the token and the image's inode, and moves the shipped fixture onto the
    fixture volume through a copy that is proven before it is renamed in
    place; the shipped fixture is kept as ``.fixture-moved-<token>`` beside
    it and ``plan.json``'s ``remoteFixture`` becomes the volume path. It
    removes no image, source or kept copy: a resumed run that finds any
    other image, made record or set of fixture paths stops as ``leftover``
    (or ``overlap`` when a path is the volume fixture) with the ``paths``
    the operator cleans up.
    ``age`` detaches the fixture image, attaches the spacer when it is
    detached (detaches it when it is attached) and attaches the fixture image
    again; the spacer target is kept until the last step passes, so a run
    stopped by a busy volume resumes at the step that stopped, and a spacer
    whose state is unknown before the target is chosen stops the run as
    ``unknown`` before any change. ``attach``
    attaches the spacer, then the fixture image. One run at a time holds the
    record directory. ``probe`` replaces the remote device reads (tests)."""
    import fcntl
    if action not in VOLUME_ACTIONS:
        raise ValueError('action is one of %s' % ', '.join(VOLUME_ACTIONS))
    record_dir = Path(record)
    path = _volume_path(record_dir)
    with open(str(record_dir / 'aged-volume.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError('another aged-volume run holds %s' % record_dir)
        volume = _volume_record(path, action, images, name)

        def remote_run(steps):
            return _remote_json(remote, _VOLUME_DEFS + probe + _VOLUME_MAIN, volume['images'], volume['name'],
                                json.dumps(steps), screen, timeout=600)
        current = remote_run([]) if action == 'age' else None
        if current and 'agingSpacer' not in volume and current['spacer']['state'] == 'unknown':
            # The spacer target cannot be chosen: stop as any unknown step does, before any change.
            return dict(current, ok=False, stopped={'reason': 'unknown', 'detail': current['spacer'].get('reason'),
                                                    'step': ['read', 'spacer']})
        steps, volume = _volume_steps(action, record_dir, volume, current)
        _write_json(path, volume)
        result = remote_run(steps)
        if result['ok'] and action in ('create', 'age'):
            volume = {key: value for key, value in volume.items() if key != 'agingSpacer'}
            if action == 'create':
                volume['created'] = True
                plan_path = record_dir / 'plan.json'
                plan = json.loads(plan_path.read_text(encoding='utf-8'))
                plan['remoteFixture'] = result['fixturePath']
                _write_json(plan_path, plan)
            _write_json(path, volume)
        return result


# The Claude bundle the AGED session runs: the enabled project-scope MemVane
# entry of the official inventory whose projectPath is the fixture, the one
# screen session of that name, the one ``claude`` process of its window 0 (the
# window prompts are pasted into) with its working directory, and every
# MemVane bundle root in the plugin cache whose ``.in_use`` names that process.
_BUNDLE_REMOTE = r'''
import glob, json, os, re, shutil, subprocess, sys
fixture, screen = os.path.expanduser(sys.argv[1]), sys.argv[2]
''' + _SCREEN_DEFS + r'''
def same(path, other):
    return isinstance(path, str) and os.path.realpath(path) == os.path.realpath(other)

def window_env(pid):
    """``WINDOW`` and ``STY`` of a process: /proc on Linux, ``ps -E`` on macOS."""
    try:
        with open('/proc/%d/environ' % pid, 'rb') as handle:
            pairs = [item.split('=', 1) for item in handle.read().decode('utf-8', 'replace').split('\0') if '=' in item]
    except OSError:
        text = subprocess.run(['ps', '-E', '-ww', '-o', 'command=', '-p', str(pid)], capture_output=True,
                              text=True).stdout
        pairs = re.findall(r'(?:^|\s)(WINDOW|STY)=(\S*)', text)
    return {key: value for key, value in pairs if key in ('WINDOW', 'STY')}

def cwd_of(pid):
    try:
        return os.readlink('/proc/%d/cwd' % pid)
    except OSError:
        pass
    lsof = shutil.which('lsof') or '/usr/sbin/lsof'
    text = subprocess.run([lsof, '-a', '-p', str(pid), '-d', 'cwd', '-Fn'], capture_output=True, text=True).stdout
    names = [line[1:] for line in text.splitlines() if line.startswith('n')]
    return names[0] if len(names) == 1 else None

out = {'entries': [], 'sessions': None, 'sessionPids': [], 'windowPids': [], 'windowPid': None, 'cwd': None,
       'cwdIsFixture': False, 'roots': {}, 'error': None}
try:
    done = subprocess.run(['claude', 'plugin', 'list', '--json'], cwd=fixture, capture_output=True,
                          text=True, timeout=120)
    listed = json.loads(done.stdout)
    if not isinstance(listed, list):
        raise ValueError('the plugin list is not an array')
except (OSError, ValueError, subprocess.TimeoutExpired) as error:
    listed, out['error'] = [], ('plugin list unreadable: %s' % error)[:200]
for entry in listed:
    if (isinstance(entry, dict) and str(entry.get('id', '')).startswith('memvane@')
            and entry.get('enabled') is True and entry.get('scope') == 'project'
            and same(entry.get('projectPath'), fixture) and isinstance(entry.get('installPath'), str)):
        kept = {key: entry.get(key) for key in ('id', 'version', 'installPath', 'projectPath')}
        kept['installReal'] = os.path.realpath(entry['installPath'])
        out['entries'].append(kept)
try:
    heads = screen_sessions(screen)
except RuntimeError as error:
    heads, out['error'] = [], out['error'] or str(error)[:200]
out['sessions'] = len(heads)
children, args, parents = {}, {}, {}
for line in subprocess.run(['ps', '-A', '-o', 'pid=,ppid=,args='], capture_output=True, text=True).stdout.splitlines():
    parts = line.split(None, 2)
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        children.setdefault(int(parts[1]), []).append(int(parts[0]))
        parents[int(parts[0])] = int(parts[1])
        args[int(parts[0])] = parts[2] if len(parts) == 3 else ''
if len(heads) == 1:
    seen, todo = set(), list(heads)
    while todo:
        pid = todo.pop()
        if pid not in seen:
            seen.add(pid)
            todo.extend(children.get(pid, []))
    out['sessionPids'] = sorted(pid for pid in seen - set(heads)
                                if os.path.basename((args.get(pid) or ' ').split()[0]) == 'claude')
    sty = '%d.%s' % (heads[0], screen)
    window = [pid for pid in out['sessionPids'] if window_env(pid) == {'WINDOW': '0', 'STY': sty}]
    # The claude process itself, not a claude it started.
    out['windowPids'] = [pid for pid in window if parents.get(pid) not in window]
if len(out['windowPids']) == 1:
    pid = out['windowPid'] = out['windowPids'][0]
    out['cwd'] = cwd_of(pid)
    out['cwdIsFixture'] = same(out['cwd'], fixture)
    for root in glob.glob(os.path.expanduser('~/.claude/plugins/cache/*/memvane/*')):
        if os.path.exists(os.path.join(root, '.in_use', str(pid))):
            out['roots'][os.path.realpath(root)] = [pid]
print(json.dumps(out))
'''

# Every recall row of the listed prompt hashes in the install log, with the version of the bundle that wrote it.
_HOOK_VERSIONS_REMOTE = _READ_REMOTE + r'''
install_id, wanted = sys.argv[1], json.loads(sys.argv[2])
rows, log = read_rows(install_id, {'recall'}, ['prompt', 'pluginVersion'])
found = {sha: [] for sha in wanted}
for row in rows:
    if row_sha(row) in found:
        found[row_sha(row)].append(row.get('pluginVersion'))
print(json.dumps({'versions': found, 'stable': log['stable']}))
'''

_CHECK_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,31}')


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, text=True, timeout=60,
                          check=True).stdout


def _resolve_commit(repo, ref):
    """The full commit SHA ``ref`` names in ``repo`` now; raises when it names no commit."""
    done = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '--quiet', '%s^{commit}' % ref],
                          capture_output=True, text=True, timeout=60)
    sha = done.stdout.strip()
    if done.returncode or not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('%s names no commit in %s' % (ref, repo))
    return sha


def _commit_release(commit, repo):
    """``(version, tag)``: the commit's ``plugin.json`` version and the newest release tag it contains."""
    tag = _git(repo, 'describe', '--tags', '--abbrev=0', '--match', 'v[0-9]*', commit).strip()
    return json.loads(_git(repo, 'show', '%s:plugin.json' % commit))['version'], tag


def _session_root(found):
    """``(installPath, None)`` of the one bundle window 0 of the session runs, or ``(None, reason)``."""
    if found.get('error'):
        return None, found['error']
    if len(found['entries']) != 1:
        return None, 'inventory: %d enabled project-scope MemVane entries for the fixture' % len(found['entries'])
    entry = found['entries'][0]
    if found.get('sessions') != 1:
        return None, '%s screen sessions of that name' % found.get('sessions')
    if found.get('windowPid') is None:
        return None, 'window 0 of the session runs %d claude processes' % len(found.get('windowPids') or [])
    if not found.get('cwdIsFixture'):
        return None, 'the window 0 claude runs in %s, not the fixture' % found.get('cwd')
    if set(found['roots']) != {entry['installReal']}:
        return None, 'the window 0 claude marks bundle roots %s, the inventory names %s' % (
            sorted(found['roots']), entry['installReal'])
    return entry['installPath'], None


def _label_prompt_shas(record_dir, plan, label):
    """``{name: sha}`` of the label's question prompts and its own edit records; raises when an edit has none."""
    q_list, e_list = _label_prompt_groups(plan, label)
    attempts = _read_attempts(_attempts_path(record_dir, label))
    matched, _unplanned = _plan_edits(attempts, e_list)
    shas = {name: prompt['sha256'] for name, prompt in q_list}
    for edit in matched:
        if edit['state'] in ('not_reached', 'attempt_mismatch'):
            raise ValueError('%s has no record of this attempt (%s)' % (edit['name'], edit['state']))
        shas[edit['name']] = edit['promptSha256']
    return shas


def _hook_versions(remote, record_dir, label, version):
    """``(status, detail)`` of the label's recall rows against ``version``."""
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    aged = json.loads((record_dir / 'aged-fixture.json').read_text(encoding='utf-8'))
    try:
        shas = _label_prompt_shas(record_dir, plan, label)
        found = _remote_json(remote, _HOOK_VERSIONS_REMOTE, aged['installId'], json.dumps(sorted(set(shas.values()))),
                             timeout=180)
    except (OSError, ValueError, RuntimeError) as error:
        return 'BLOCKED', {'error': str(error)[:200]}
    rows = {name: found['versions'].get(sha) or [] for name, sha in shas.items()}
    missing = sorted(name for name, versions in rows.items() if not versions)
    other = sorted(name for name, versions in rows.items() if any(value != version for value in versions))
    detail = {'version': version, 'rows': rows, 'missing': missing, 'otherVersion': other}
    return ('PASS' if not missing and not other else 'BLOCKED'), detail


def _write_bundle(record_dir, out):
    _write_json(record_dir / ('bundle-%s.json' % out['check']), out)
    return out


def _prepared_release(plan, release_of):
    """The version of the release ``prepare`` pinned; raises when the pinned commit is not a release."""
    pinned = plan.get('commit')
    if not pinned:
        raise ValueError('plan.json pins no release commit: run prepare --commit TAG')
    version, tag = release_of(pinned)
    if tag != 'v' + str(version):
        raise ValueError('the prepared commit carries plugin.json %s, not its release %s' % (version, tag))
    return version


def _exact_identity(identity, version):
    """``(status, note)``: every bundle file is the commit's, and the bundle's version is the commit's."""
    if identity['different'] or identity['versions'] != [str(version)]:
        return 'FAIL', '%d files differ from the commit, versions %s' % (len(identity['different']),
                                                                         identity['versions'])
    return 'PASS', ''


def aged_bundle(remote, record, commit, check, *, label=None, screen=DEFAULT_SCREEN, repo=None, tree=None,
                release_of=None, resolve=None):
    """Check that the AGED session runs the bundle of ``commit``; writes ``AGED/bundle-<check>.json``.

    ``commit`` ``None`` takes the install commit recorded in
    ``AGED/aged-install.json``. The commit's ``plugin.json`` version must be
    the newest release tag the commit contains (a bundle the marketplace
    serves between releases carries the last release's version). Before an
    install commit is recorded (the preparation), that version must also be
    the version of the release ``prepare`` pinned in ``plan.json``
    (``commit``). Otherwise the check is refused as ``BLOCKED`` before
    anything is read. The bundle is the one enabled project-scope MemVane
    entry of the fixture in ``claude plugin list --json``; the one screen
    session of that name must run one ``claude`` process in window 0, whose
    working directory is the fixture and which marks that root and no other
    MemVane root ``.in_use``; every file of the root must be the commit's,
    documents included, and its version the commit's. With ``label`` every
    recall row of the label's question prompts and of its own edit records
    (``promptSha256``) must carry the commit's version. A step that cannot be
    read makes the check ``BLOCKED``. ``commit`` is read once as the full
    commit SHA it names in ``repo`` (this checkout); the version, the file
    hashes and the record all take that SHA, so a branch that moves on does
    not move the check. A ``PASS`` records that SHA as the install commit.
    ``tree``, ``release_of`` and ``resolve`` replace the commit's file
    hashes, its ``(version, tag)`` reader and the SHA reading (tests)."""
    from scripts import release_smoke as rs
    if not _CHECK_RE.fullmatch(check or ''):
        raise ValueError('--check is letters, digits and -')
    repo = repo or rs.ROOT
    release_of = release_of or (lambda sha: _commit_release(sha, repo))
    resolve = resolve or (lambda ref: _resolve_commit(repo, ref))
    record_dir = Path(record)
    plan = json.loads((record_dir / 'plan.json').read_text(encoding='utf-8'))
    install_file = record_dir / INSTALL_RECORD
    recorded = json.loads(install_file.read_text(encoding='utf-8'))['commit'] if install_file.exists() else None
    named = commit or recorded
    if not named:
        raise ValueError('no --commit and no install commit recorded in %s' % install_file)
    out = {'check': check, 'commit': None, 'commitRef': named, 'recordedCommit': recorded, 'label': label}
    try:
        commit = out['commit'] = resolve(named)
        version, tag = release_of(commit)
        prepared = None if recorded else _prepared_release(plan, lambda ref: release_of(resolve(ref)))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        out.update(status='BLOCKED', reason='commit release unreadable: %s' % str(error)[:200])
        return _write_bundle(record_dir, out)
    out.update(version=version, releaseTag=tag, preparedVersion=prepared)
    if tag != 'v' + str(version):
        out.update(status='BLOCKED', reason='plugin.json version %s of the commit is not its release %s'
                   % (version, tag))
        return _write_bundle(record_dir, out)
    if prepared is not None and version != prepared:
        out.update(status='BLOCKED', reason='plugin.json version %s of the commit is not the prepared release %s'
                   % (version, prepared))
        return _write_bundle(record_dir, out)
    try:
        found = _remote_json(remote, _BUNDLE_REMOTE, plan['remoteFixture'], screen, timeout=180)
    except RuntimeError as error:
        found = {'error': 'bundle read failed: %s' % error}
    installed, reason = _session_root(found)
    out['session'] = found
    if installed is None:
        out.update(status='BLOCKED', reason=reason)
    else:
        try:
            identity = rs.installed_identity(remote, commit, installed, tree=tree, root=repo)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
            identity = None
            out.update(status='BLOCKED', reason='bundle files unreadable: %s' % str(error)[:200])
        if identity is not None:
            out['identity'] = identity
            status, note = _exact_identity(identity, version)
            out.update(status=status, reason=note)
    if out['status'] == 'PASS' and label:
        status, out['hooks'] = _hook_versions(remote, record_dir, label, version)
        if status != 'PASS':
            out.update(status=status, reason='recall rows without the commit version')
    if out['status'] == 'PASS':
        _write_json(install_file, {'commit': commit, 'version': version, 'check': check})
    return _write_bundle(record_dir, out)
