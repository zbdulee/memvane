"""Q1 RS-AGED remote prompt generation, sequential sender, collector, and writer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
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
stored = None
try:
    db = sqlite3.connect('file:%s/journal.sqlite?mode=rw' % install_dir(install_id), uri=True)
    try:
        db.execute('PRAGMA query_only = ON')
        stored = json.loads(db.execute('select record from reader where id=1').fetchone()[0])['project_node']
    finally:
        db.close()
except (sqlite3.Error, TypeError, ValueError, KeyError, IndexError):
    stored = None
live = os.stat(os.path.expanduser(project))
print(json.dumps({
    'rows': picked,
    'bind': {'rows': span, 'log': {'complete': gap is None, 'reason': gap}, 'intervals': intervals,
             'windowLeft': left},
    'storedDev': stored[0] if stored else None,
    'storedIno': stored[1] if stored else None,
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
