"""Run actual release publication, verification and retention writers in an archive."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess
import time
from unittest.mock import patch

import memvane
from memvane.wiki.compile.wiki_compile import markdown_page
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace


def _stop(*_args, **_kwargs):
    os._exit(41)


def _stop_after(stack, owner, method, *, committed=False):
    write = getattr(owner, method)

    def interrupt(*args, **kwargs):
        result = write(*args, **kwargs)
        if not committed or result is True:
            _stop()
        return result

    stack.enter_context(patch.object(owner, method, interrupt))


def _stop_after_returned_error(stack):
    from memvane.wiki.pipeline.decisions import DecisionLedgerMixin

    write = DecisionLedgerMixin.track_paid_attempt

    def interrupt(*args, **kwargs):
        result = write(*args, **kwargs)
        if kwargs.get('outcome') == 'unconfirmed_extractor_exit':
            _stop()
        return result

    stack.enter_context(patch.object(DecisionLedgerMixin, 'track_paid_attempt', interrupt))


def _verify_until_stop(root, config, mode):
    from memvane.wiki.pipeline import publish
    from memvane.wiki.verify import wiki_verify_worker as worker

    def answer(*_args):
        with (root / 'entered').open('ab') as stream:
            stream.write(b'x')
        return {'verdict': 'pass', 'claims': [{'claim': 'Decision', 'supported': True,
                'sourcePath': 'decision.md', 'quote': 'The source records the decision.'}],
                'reasons': []}, None, 0

    with ExitStack() as stack:
        stack.enter_context(patch.object(engines, 'run_extractor', answer))
        if mode == 'p05':
            stack.enter_context(patch.object(publish, '_unlink_if_present', _stop))
        elif mode in ('p06', 'h18'):
            _stop_after(stack, worker, '_record_raw_verdict', committed=True)
        elif mode == 'p07-before':
            _stop_after(stack, publish, '_exchange')
        else:
            _stop_after(stack, worker, '_commit_verified_image')
        verify.run(root, config, config['compile'])


def _discard(root, config, target, mode):
    from memvane.kernel import atomic_rename
    from memvane.route import api as route
    from memvane.wiki.pipeline.discard_exchange import DiscardExchangeMixin

    def answer(*_args):
        with (root / 'entered').open('ab') as stream:
            stream.write(b'x')
        return {'verdict': 'fail', 'claims': [{'claim': 'Decision', 'supported': False,
                'sourcePath': 'decision.md', 'quote': 'The source records the decision.'}],
                'reasons': ['contradicted']}, None, 0

    with patch.object(engines, 'run_extractor', answer), \
            patch.object(route, 'check_host_bundles', return_value=([], 'fixture-hosts')), \
            patch.object(route, 'bundle_fingerprint', return_value='fixture-hosts'):
        assert verify.run(root, config, config['compile'])['processed'] == 1
        assert verify.enqueue_manual_review(root, config, target, engine='claude')['status'] == 'queued'
        with ExitStack() as stack:
            if mode == 'discard-prepared':
                stack.enter_context(patch.object(atomic_rename, 'rename_exchange', _stop))
            elif mode == 'discard-exchanged':
                stack.enter_context(patch.object(DiscardExchangeMixin, '_commit_discard_stage3', _stop))
            elif mode == 'discard-committed':
                _stop_after(stack, DiscardExchangeMixin, '_commit_discard_stage3')
            assert verify.run(root, config, config['compile'])['processed'] == 1


def _orphan_provider(root):
    from memvane.runtime import api as runtime

    lock = workspace.try_compile_run_lock(root)
    assert lock is not None
    with runtime.coordinator(root / 'provider-state').quiesce_provider() as fd:
        with pipeline.open_pipeline(root) as store:
            assert len(store.claim_jobs('verify', os.getpid(), 'tagged-provider')) == 1
        # The pipe remains open in the child after the claim and provider owner exit.
        subprocess.Popen([sys.executable, '-B', '-c', 'import sys; print("leased", flush=True); sys.stdin.read()'],
                         pass_fds=(fd,))
        _stop()


def run(root, name, rev, mode, config):
    wiki = root / '.memvane/wiki'
    target = wiki / f'concepts/{name}.md'
    source = {key: rev[key] for key in ('kind', 'collection', 'path')}
    revisions = [] if mode == 'no-revision' else [rev]
    image = markdown_page({'title': name, 'sources': [source], 'sourceRevisions': revisions},
                          'The source records the decision.', 'generated', [], rev['sha256']).encode()
    rel = target.relative_to(root).as_posix()
    job = {'kind': 'review', 'targetPath': rel, 'sourceRevisions': revisions, 'sourceHash': rev['sha256'],
           'expectedTargetHash': hashlib.sha256(image).hexdigest(), 'sources': [source],
           'authoritativeSources': [source], 'engine': 'claude'}
    generation = {'action': 'created', 'targetPath': rel, 'sourceHash': rev['sha256'], 'status': 'generated'}
    if mode == 'provider-child':
        return _orphan_provider(root)
    if mode == 'manual-review':
        return verify.enqueue_manual_review(root, config, rel, engine='claude')
    if mode == 'reload':
        return verify.reconcile_unreviewed(root, config)
    if mode == 'verify':
        return verify.run(root, config, config['compile'])
    if mode.startswith('discard'):
        return _discard(root, config, rel, mode)
    if mode == 'replace':
        job.update(kind='replace', expectedTargetHash=hashlib.sha256(target.read_bytes()).hexdigest())
        generation.update(action='updated')
        assert verify.enqueue_review(root, job, image, generation=generation)
        return target.stat().st_ino
    if mode == 'revive':
        from memvane.wiki.compile import wiki_compile as writer

        candidate = {'title': name, 'canonicalKey': name, 'suggestedType': 'concept', 'targetPath': rel,
                     'summary': 'The source records the decision.', 'confidence': 'high', 'sources': [source],
                     'authoritativeSources': [source], 'sourceRevisions': [rev], 'engine': 'claude',
                     'trigger': 'post_tool_source'}
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            assert writer._compile_locked(root, config, config['compile'], wiki, candidate) == 0
        return target.stat().st_ino
    if mode in ('p05', 'p06', 'p07-before', 'p07-after', 'h18'):
        return _verify_until_stop(root, config, mode)
    if mode == 'owner':
        lock = workspace.try_compile_run_lock(root)
        assert lock is not None
        try:
            with pipeline.open_pipeline(root) as store:
                assert len(store.claim_jobs('verify', os.getpid(), 'tagged')) == 1
            print('claimed', flush=True)
            sys.stdin.read()
        finally:
            os.close(lock)
        return None
    if mode in ('interrupt', 'interrupt-codex', 'unavailable', 'refund', 'invalid', 'invalid-codex',
                'returned-error', 'returned-error-stop', 'transport', 'stall', 'before-reservation',
                'unavailable-before-close', 'unavailable-after-close'):
        from memvane.wiki.engines.execution import _InvocationReason
        from memvane.wiki.verify import wiki_verify_worker as worker

        def enter(*_args):
            if mode.startswith('unavailable'):
                return None, _InvocationReason('extractor_failed', 'cli_absent'), 127
            if mode == 'refund':
                return None, _InvocationReason('resource_deferred', 'admission'), 75
            with (root / 'entered').open('ab') as stream:
                stream.write(b'x')
            if mode in ('invalid', 'invalid-codex'):
                return None, 'invalid_extractor_json', 0
            if mode in ('returned-error', 'returned-error-stop'):
                return None, 'unconfirmed_extractor_exit', None
            if mode == 'transport':
                return None, 'extractor_timeout', None
            os._exit(41)
        with ExitStack() as stack:
            stack.enter_context(patch.object(engines, 'run_extractor', enter))
            if mode in ('interrupt-codex', 'invalid-codex'):
                settings = engines.extractor_settings()
                settings = {**settings, 'phaseClis': {**settings['phaseClis'], 'verify': 'codex'}}
                stack.enter_context(patch.object(engines, 'extractor_settings', return_value=settings))
            if mode == 'before-reservation':
                stack.enter_context(patch.object(worker, '_invoke_review_plan', _stop))
            if mode == 'returned-error-stop':
                _stop_after_returned_error(stack)
            if mode.endswith('-close'):
                from memvane.wiki.pipeline.verify_queue import VerifyQueueMixin

                if mode == 'unavailable-before-close':
                    stack.enter_context(patch.object(VerifyQueueMixin, 'finish_verify_job', _stop))
                else:
                    _stop_after(stack, VerifyQueueMixin, 'finish_verify_job')
            result = verify.run(root, config, config['compile'])
        if mode == 'transport':
            # Another job's answer releases the transport backoff; the failure count stays.
            with pipeline.open_pipeline(root) as store:
                store.clear_transport_failures('claude', started_ns=time.time_ns())
        return result
    if mode == 'settle':
        def settle(*_args):
            with (root / 'entered').open('ab') as stream:
                stream.write(b'x')
            return {'verdict': 'inconclusive', 'claims': [], 'reasons': ['insufficient evidence']}, None, 0

        with patch.object(engines, 'run_extractor', settle):
            return verify.run(root, config, config['compile'])
    with ExitStack() as stack, workspace.card_write_lock(root), workspace.mutation_lock(root):
        if mode in ('p01', 'p02', 'p03', 'p04'):
            from memvane.wiki.pipeline import publish
            from memvane.wiki.pipeline.store import PipelineStore
            if mode == 'p01':
                stack.enter_context(patch.object(publish, '_write_temp', _stop))
            elif mode == 'p02':
                stack.enter_context(patch.object(PipelineStore, 'begin_publish_txn', _stop))
            elif mode == 'p03':
                stack.enter_context(patch.object(publish, '_create_into_place', _stop))
            else:
                _stop_after(stack, publish, '_create_into_place')
        if mode in ('rebirth', 'rebirth-review'):
            target.unlink()
        assert verify.publish_first_card(root, wiki, job, image,
                                         review=mode in ('review', 'rebirth-review', 'p01', 'p02', 'p03', 'p04'),
                                         manifest=generation)
    if mode == 'prune':
        with pipeline.open_pipeline(root) as store:
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
    return target.stat().st_ino


if __name__ == '__main__':
    bundle, root, name, revision, mode, cfg = sys.argv[1:]
    assert Path(memvane.__file__).resolve().is_relative_to(Path(bundle).resolve())
    print(json.dumps(run(Path(root), name, json.loads(revision), mode, json.loads(cfg))))
