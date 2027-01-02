"""SessionStart lines: an older hook session, and the edit tools whose edits are captured."""
from datetime import datetime
import os
import time

from memvane.kernel.memvane_version import version_key

HOOK_EVENTS = frozenset(('recall', 'update', 'update-queued', 'gate', 'posttool',
                         'index', 'compile', 'file-change-event'))
RECENT_SECONDS = 3600
# The hosts whose edit hook hands learning a case, and the edit tools to name there.
# Hermes runs no edit recall, so none of its edits becomes a case.
EDIT_TOOLS = {'claude': 'Edit or Write', 'codex': 'apply_patch'}


def older_hook_seen(rows, installed, now, host, session):
    if not isinstance(session, str) or not session:
        return False
    latest = None
    for row in rows:
        if not isinstance(row, dict) or row.get('event') not in HOOK_EVENTS:
            continue
        if row.get('host') != host or row.get('session') != session:
            continue
        try:
            stamp = datetime.fromisoformat(row['ts'].replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                continue
            stamp = stamp.timestamp()
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue
        if not 0 <= now - stamp <= RECENT_SECONDS:
            continue
        version = version_key(row.get('pluginVersion'))
        if version is None:
            continue
        if latest is None or stamp >= latest[0]:
            latest = (stamp, version)
    return latest is not None and latest[1] < installed


def append_notice(decision, notice, host, payload):
    from memvane.diagnostics import api as diagnostics
    from memvane.runtime import api as runtime
    try:
        root = diagnostics.state_root_for_decision(decision)
        bundle = runtime.background_bundle()
        installed = bundle.installed_version(host=host)
        if root is None or installed is None or bundle.version is None or bundle.version >= installed:
            return notice
        rows = diagnostics.build_progress_events(root)
        if older_hook_seen(rows, installed, time.time(), host, diagnostics.session_id(payload)):
            line = ('[memvane] 이 세션은 옛 버전 hook을 실행합니다. '
                    '최신 버전을 적용하려면 세션을 다시 열어 주세요.')
            return notice + '\n' + line if notice else line
    except Exception:
        pass
    return notice


def append_edit_hint(decision, notice, host, payload):
    """Ask for the host's edit tools while an edit in this checkout becomes a learning case.

    ``decision`` is the route the hook accepted: a main checkout, or a linked
    worktree whose own capture switch counts too. A resumed session keeps its
    earlier SessionStart lines, so one that began without this line gets it only after
    a clear or compaction; every other source starts a context without them.
    """
    try:
        from memvane.host import edit_recall
        from memvane.settings.api import find_project_config
        tools = EDIT_TOOLS.get(host)
        if (tools is None or payload.get('source') == 'resume'
                or os.environ.get(edit_recall.SWITCH, '').strip().lower() == 'off'):
            return notice
        main = decision
        if decision['state'] == 'worktree':
            main = decision['mainRoute']
            if decision['worktreeSettings']['capture'] is not True:
                return notice
        # The route is proved, so its install id spares this read the store.
        config = find_project_config(main['projectRoot'], install_id=main['installId'])['config']
        if (config['contextLearning']['capture'] is not True
                or config['sharedLearning']['enabled'] is not True):
            return notice
    except Exception:  # noqa: BLE001 - a hint only: SessionStart never fails on it
        return notice
    return notice + ('\n[memvane] Change project files with ' + tools + ' so MemVane can learn from the '
                     'edits; use shell commands to change files only for bulk or generated changes.')
