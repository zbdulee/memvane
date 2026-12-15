"""Run the staged release cursor writer using the fixture's selected route."""
import json
import os
from pathlib import Path
import sys
from memvane.wiki.intake import wiki_discovery as cursor


def main():
    from tests.support.case import require_fixture_env

    require_fixture_env()
    decision = json.loads(sys.stdin.read())
    if sys.argv[1] == 'path':
        print(json.dumps({'path': str(cursor._paths(decision)[0])}))
        raise SystemExit
    if sys.argv[1] in ('publish', 'publish_locked'):
        from contextlib import ExitStack
        from unittest.mock import patch
        from memvane.sync import api as sync
        from tests.support.sync_harness import coordinator, start_service
        with ExitStack() as stack:
            if sys.argv[1] == 'publish_locked':
                stack.enter_context(cursor._locked(cursor._paths(decision)[2], 0))
                stack.enter_context(patch.object(cursor, 'WORKER_LOCK_SECONDS', 0))
            result = sync.run(Path(decision['projectRoot']), coordinator=coordinator(), report={},
                              start_service=start_service)
        print(json.dumps(result))
        raise SystemExit
    if sys.argv[1] == 'seal':
        from memvane.journal import api as journal
        from memvane.runtime.api import sync_owner
        with sync_owner(Path(decision['storePath'])) as owner:
            status, _proof = journal.resettle_selection(decision, owner)
        print(status)
        raise SystemExit
    if sys.argv[1] in ('grant', 'scan_accepted', 'scan_capped', 'stop_after_ack'):
        granted = cursor.record_grant(decision, 'sync', engine='codex')
        assert cursor.activate_grant(decision, 'sync', granted)
        if sys.argv[1] == 'grant':
            print(json.dumps({'grant': granted}))
            raise SystemExit
        if sys.argv[1] == 'scan_capped':
            os.environ['QMD_SYNC_COMPILE_MAX'] = '1'
    snapshot = cursor._raw_snapshot(decision, [decision['collections'][0]['name']])
    if sys.argv[1] == 'seed':
        cursor.seed_source_snapshot(decision, snapshot, generation=sys.argv[2])
    else:
        if sys.argv[1] == 'stop_after_ack':
            # Stop the released writer after its real cursor ACK and before grant removal.
            drop = cursor._drop

            def stop(path, decision, ids, **kwargs):
                if granted in ids:
                    print(json.dumps({'grant': granted}))
                    raise SystemExit
                return drop(path, decision, ids, **kwargs)

            cursor._drop = stop
        result = cursor.drain_after_sync(decision, cursor.observe_grants(decision), recheck=lambda: None,
                                         view_generation='tag-scan', raw_snapshot=snapshot)
        print(json.dumps(result))


if __name__ == '__main__':
    main()
