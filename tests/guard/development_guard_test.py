"""Small sequential guard tests: no model, host probes or heavy child jobs."""
import importlib.util
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

path=Path(__file__).resolve().parents[2]/'scripts/development_guard.py'
spec=importlib.util.spec_from_file_location('development_guard',path)
guard=importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def proc(pid,ppid,group,start='start',rss=10,cpu=2):
    return {'pid':pid,'ppid':ppid,'pgid':group,'start':start,
            'rss_bytes':rss,'cpu_percent':cpu}


class GuardChecks(unittest.TestCase):
    def test_review_and_hash_use_guard_without_model_resource_limits(self):
        from types import SimpleNamespace
        argv=['development_guard.py','--kind','review','--','codex','exec','-s','read-only','-']
        with patch.object(sys,'argv',argv), patch.object(guard,'state_root',return_value=Path('/synthetic')), \
             patch.object(guard,'run_job',return_value=0) as run:
            self.assertEqual(guard.main(),0)
        args=run.call_args.args[0]
        self.assertEqual(args.kind,'review')
        self.assertEqual(args.command,['codex','exec','-s','read-only','-'])
        sample={'total_bytes':10000,'available_percent':20,'pressure':'warning',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        for kind,command in [('review',args.command),('hash',['git','status'])]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder, \
                 patch.object(guard,'execution_hold',return_value=False), \
                 patch.object(guard,'system_sample',return_value=sample), \
                 patch.object(guard,'processes',side_effect=[[],[proc(500,1,500)],[]]), \
                 patch.object(guard.subprocess,'Popen',return_value=SimpleNamespace(pid=500,poll=lambda:0)), \
                 patch.object(guard.time,'sleep'):
                self.assertEqual(guard.run_job(SimpleNamespace(kind=kind,command=command,
                    max_seconds=60,sample_seconds=2),Path(folder)),0)
                state=guard.json.loads((Path(folder)/'active.json').read_text())
                self.assertEqual(state['kind'],kind)
                self.assertFalse(state['resourceLimits'])
                self.assertTrue(state['settled'] and state['completed'])

    def test_one_global_lease_excludes_other_kinds_and_checkouts(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with guard.Lease(root):
                with self.assertRaisesRegex(guard.GuardError,'busy'):
                    with guard.Lease(root):pass
            with guard.Lease(root):pass

    def test_ordinary_tests_share_three_slots_and_a_fourth_is_busy(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with guard.Lease(root,shared=True) as a, guard.Lease(root,shared=True) as b, \
                 guard.Lease(root,shared=True) as c:
                self.assertEqual(sorted((a.slot,b.slot,c.slot)),[0,1,2])
                with self.assertRaisesRegex(guard.GuardError,'busy'):
                    with guard.Lease(root,shared=True):pass
                freed=b.slot;b.__exit__(None,None,None)
                with guard.Lease(root,shared=True) as again:self.assertEqual(again.slot,freed)
            self.assertEqual(guard.TEST_SLOTS,3)

    def test_shared_tests_and_exclusive_jobs_exclude_each_other(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with guard.Lease(root,shared=True):
                with self.assertRaisesRegex(guard.GuardError,'busy'):
                    with guard.Lease(root):pass
            with guard.Lease(root):
                with self.assertRaisesRegex(guard.GuardError,'busy'):
                    with guard.Lease(root,shared=True):pass
            with guard.Lease(root,shared=True):pass

    def test_older_copy_exclusive_heavy_lock_still_excludes_shared_tests(self):
        import fcntl
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def older_copy():
                # What an older checkout's guard does: LOCK_EX on heavy.lock only.
                fd=os.open(root/'heavy.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);return fd
            fd=older_copy()
            try:
                with self.assertRaisesRegex(guard.GuardError,'busy'):
                    with guard.Lease(root,shared=True):pass
            finally:os.close(fd)
            with guard.Lease(root,shared=True):
                with self.assertRaises(BlockingIOError):older_copy()

    def test_shared_lease_rejects_unsafe_slot_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);target=root/'other';target.write_text('unchanged')
            (root/'test-slot-0.lock').symlink_to(target)
            with self.assertRaises(guard.GuardError):
                with guard.Lease(root,shared=True):pass
            self.assertEqual(target.read_text(),'unchanged')

    def test_lease_mode_follows_kind_exclusive_flag_and_calibration(self):
        from types import SimpleNamespace
        cases=[(SimpleNamespace(kind='test'),True),
               (SimpleNamespace(kind='test',exclusive=True),False),
               (SimpleNamespace(kind='test',calibration_envelope='/x.json'),False),
               (SimpleNamespace(kind='model-test'),False),(SimpleNamespace(kind='backup'),False),
               (SimpleNamespace(kind='hash'),False),(SimpleNamespace(kind='review'),False)]
        for args,shared in cases:
            with self.subTest(args=args):self.assertEqual(guard.shared_test(args),shared)
        argv=['development_guard.py','--kind','test','--exclusive','--','node','--test']
        with patch.object(sys,'argv',argv), patch.object(guard,'state_root',return_value=Path('/synthetic')), \
             patch.object(guard,'run_job',return_value=0) as run:
            self.assertEqual(guard.main(),0)
        self.assertTrue(run.call_args.args[0].exclusive)

    def test_shared_runs_keep_state_per_slot_and_exclusive_runs_check_every_slot(self):
        from types import SimpleNamespace
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        def launch(root,args):
            child=SimpleNamespace(pid=500,poll=lambda:0)
            with patch.object(guard,'execution_hold',return_value=False), \
                 patch.object(guard,'system_sample',return_value=sample), \
                 patch.object(guard,'processes',side_effect=[[],[proc(500,1,500)],[]]), \
                 patch.object(guard.subprocess,'Popen',return_value=child) as popen, \
                 patch.object(guard.time,'sleep'):
                return guard.run_job(args,root),popen
        test=lambda:SimpleNamespace(kind='test',command=['node','--test'],max_seconds=60,sample_seconds=2)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            # Two neighbours are running: their unsettled slot state does not block a third.
            for slot in (0,1):guard.put(root/f'active-test-slot-{slot}.json',{'settled':False,'status':'running'})
            with guard.Lease(root,shared=True), guard.Lease(root,shared=True):
                code,popen=launch(root,test())
                self.assertEqual(code,0)
                self.assertEqual(len(popen.call_args.kwargs['pass_fds']),2)
            state=guard.json.loads((root/'active-test-slot-2.json').read_text())
            self.assertTrue(state['settled'] and state['completed'])
            self.assertEqual(state['slot'],2)
            self.assertFalse((root/'active.json').exists())
            # A free slot that still records an unsettled run is a leftover and blocks.
            with self.assertRaisesRegex(guard.GuardError,'unsettled'):launch(root,test())
            # Exclusive work sees leftovers in any slot.
            guard.put(root/'active-test-slot-0.json',{'settled':True})
            with self.assertRaisesRegex(guard.GuardError,'unsettled'):
                launch(root,SimpleNamespace(kind='hash',command=['git','status'],max_seconds=60,sample_seconds=2))
            guard.put(root/'active-test-slot-1.json',{'settled':True})
            code,popen=launch(root,SimpleNamespace(kind='test',exclusive=True,command=['node','--test'],
                max_seconds=60,sample_seconds=2))
            self.assertEqual(code,0)
            self.assertEqual(len(popen.call_args.kwargs['pass_fds']),1)
            state=guard.json.loads((root/'active.json').read_text())
            self.assertTrue(state['settled'] and state['completed'])
            self.assertNotIn('slot',state)

    def test_symlink_lock_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);target=root/'other';target.write_text('unchanged')
            (root/'heavy.lock').symlink_to(target)
            with self.assertRaises(guard.GuardError):
                with guard.Lease(root):pass
            self.assertEqual(target.read_text(),'unchanged')

    def test_tree_includes_detached_descendant_and_retains_reparented_identity(self):
        tree=guard.OwnedTree(500)
        rows=[proc(500,1,500),proc(501,500,501),proc(502,501,502),proc(800,1,800)]
        owned=tree.observe(rows)
        self.assertEqual(set(owned),{500,501,502})
        rows=[proc(501,1,501),proc(502,501,502),proc(800,1,800)]
        self.assertEqual(set(tree.observe(rows)),{501,502})
        rows=[proc(501,1,900,start='reused'),proc(800,1,800)]
        self.assertEqual(tree.observe(rows),{})

    def test_reused_original_group_is_never_adopted_after_its_anchor_disappears(self):
        tree=guard.OwnedTree(500)
        tree.observe([proc(500,1,500),proc(501,500,501)])
        tree.observe([proc(501,1,501)])
        owned=tree.observe([proc(500,1,500,start='new-user'),proc(502,500,500,start='new-user'),proc(501,1,501)])
        self.assertEqual(set(owned),{501})

    def test_sampling_sleep_and_config_cannot_exceed_remaining_budget(self):
        self.assertEqual(guard.sleep_budget(5,2),2)
        self.assertEqual(guard.sleep_budget(5,-1),0)
        with self.assertRaises(guard.GuardError):guard.validate_budgets(86400,6)

    def test_home_override_does_not_create_another_user_wide_lock(self):
        from types import SimpleNamespace
        with patch.dict(os.environ,{'HOME':'/tmp/isolated-test-home'}), \
             patch.object(guard.pwd,'getpwuid',return_value=SimpleNamespace(pw_dir='/real-user-home')):
            self.assertTrue(str(guard.state_root()).startswith('/real-user-home/'))

    def test_whole_tree_rss_cpu_and_process_count_are_checked(self):
        policy=guard.Policy()
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        self.assertIsNone(guard.violation(policy,sample,[],0))
        self.assertEqual(guard.violation(policy,sample,[proc(1,0,1,rss=1000),proc(2,1,1,rss=1000)],0),'tree_rss')
        self.assertEqual(guard.violation(policy,sample,[proc(1,0,1,cpu=70),proc(2,1,1,cpu=70)],0),'tree_cpu')
        self.assertEqual(guard.violation(policy,sample,[proc(i,0,i,rss=0,cpu=0) for i in range(33)],0),'tree_process_count')

    def test_os_pressure_swap_growth_relative_available_and_unknown_stop(self):
        policy=guard.Policy()
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        self.assertIsNone(guard.violation(policy,{**sample,'pressure':'warning'},[],0))
        self.assertIsNone(guard.violation(policy,{**sample,'swap_bytes':1000},[],0))
        for changes,reason in [({'pressure':'critical'},'os_memory_pressure'),
                ({'available_percent':19},'relative_available'),
                ({'available_percent':None},'monitor_unavailable'),
                ({'swap_bytes':1001},'swap_growth'),({'load_per_cpu':2},'system_load')]:
            self.assertEqual(guard.violation(policy,{**sample,**changes},[],0),reason)

    def test_ordinary_regression_does_not_use_model_resource_limits(self):
        policy=guard.Policy();policy.resource_limits=False
        sample={'total_bytes':10000,'available_percent':20,'pressure':'warning',
                'swap_bytes':200,'load_per_cpu':2,'cpu_count':2}
        rows=[proc(500,1,500,rss=2000,cpu=100)]
        self.assertIsNone(guard.violation(policy,sample,rows,0))
        self.assertEqual(guard.violation(policy,sample,
            [proc(i,0,i) for i in range(33)],0),'tree_process_count')

    def test_actual_model_test_keeps_resource_limits_and_sequential_launcher(self):
        sample={'total_bytes':10000,'available_percent':70,'pressure':'warning',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        self.assertIsNone(guard.violation(guard.Policy(),sample,[],0))
        self.assertIsNone(guard.violation(guard.Policy(),{**sample,'available_percent':20},[],0))
        self.assertEqual(guard.violation(guard.Policy(),{**sample,'available_percent':19},[],0),'relative_available')
        sample['pressure']='normal'
        self.assertEqual(guard.violation(guard.Policy(),sample,[proc(500,1,500,cpu=150)],0),'tree_cpu')
        self.assertEqual(guard.command_for('model-test',['node','--test','one.test.mjs']),
            ['node','--test','--test-concurrency=1','one.test.mjs'])

    def test_model_test_child_gets_private_run_identity(self):
        from types import SimpleNamespace
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        with tempfile.TemporaryDirectory() as folder:
            child=SimpleNamespace(pid=500,poll=lambda:0)
            args=SimpleNamespace(kind='model-test',command=['node','--test','one.test.mjs'],
                max_seconds=60,sample_seconds=2)
            with patch.object(guard,'execution_hold',return_value=False), \
                 patch.object(guard,'system_sample',return_value=sample), \
                 patch.object(guard,'processes',side_effect=[[],[proc(500,1,500)],[]]), \
                 patch.object(guard.subprocess,'Popen',return_value=child) as launch, \
                 patch.object(guard.time,'sleep'):
                self.assertEqual(guard.run_job(args,Path(folder)),0)
            env=launch.call_args.kwargs['env']
            checkpoint=guard.json.loads((Path(env['QMD_DEVELOPMENT_GUARD_RUN'])/'checkpoint.json').read_text())
            self.assertEqual(env['QMD_DEVELOPMENT_GUARD_NONCE'],checkpoint['proofNonce'])
            self.assertEqual(checkpoint['kind'],'model-test')
            self.assertTrue(checkpoint['settled'])

    def test_test_child_gets_a_private_temp_runtime_root_never_an_inherited_bad_one(self):
        from types import SimpleNamespace
        from memvane.runtime.api import in_platform_temp
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        for inherited in ('relative/root','/usr','/tmp',None):
            with self.subTest(inherited=inherited), tempfile.TemporaryDirectory() as folder:
                child=SimpleNamespace(pid=500,poll=lambda:0)
                args=SimpleNamespace(kind='test',command=['node','--test','one.test.mjs'],
                    max_seconds=60,sample_seconds=2)
                env_patch={'MEMVANE_TEST_RUNTIME_ROOT':inherited or ''}
                with patch.dict(guard.os.environ,env_patch), \
                     patch.object(guard,'execution_hold',return_value=False), \
                     patch.object(guard,'system_sample',return_value=sample), \
                     patch.object(guard,'processes',side_effect=[[],[proc(500,1,500)],[]]), \
                     patch.object(guard.subprocess,'Popen',return_value=child) as launch, \
                     patch.object(guard.time,'sleep'):
                    self.assertEqual(guard.run_job(args,Path(folder)),0)
                root=launch.call_args.kwargs['env']['MEMVANE_TEST_RUNTIME_ROOT']
                self.assertNotEqual(root,inherited)
                self.assertTrue(os.path.isabs(root) and in_platform_temp(root),root)
                # The run's own root is removed once the run settles.
                self.assertFalse(os.path.exists(root))
        # A usable inherited root (private dir in the platform temp area) is kept.
        with tempfile.TemporaryDirectory(dir=guard.trusted_temp_dir()) as keep:
            os.chmod(keep,0o700)
            self.assertTrue(guard.usable_test_runtime_root(os.path.realpath(keep)))
            os.chmod(keep,0o755)
            self.assertFalse(guard.usable_test_runtime_root(os.path.realpath(keep)))

    def test_low_available_allows_mock_job_but_refuses_actual_model(self):
        from types import SimpleNamespace
        sample={'total_bytes':10000,'available_percent':20,'pressure':'warning',
                'swap_bytes':200,'load_per_cpu':2,'cpu_count':2}
        for kind,code in [('test',0),('model-test',75)]:
            with tempfile.TemporaryDirectory() as folder:
                child=SimpleNamespace(pid=500,poll=lambda:0)
                args=SimpleNamespace(kind=kind,command=['node','--test'],max_seconds=60,sample_seconds=2)
                with patch.object(guard,'execution_hold',return_value=False), \
                     patch.object(guard,'system_sample',return_value=sample), \
                     patch.object(guard,'processes',side_effect=[[],[proc(500,1,500,cpu=150)],[]]), \
                     patch.object(guard.subprocess,'Popen',return_value=child) as launch, \
                     patch.object(guard.time,'sleep'):
                    self.assertEqual(guard.run_job(args,Path(folder)),code)
                    self.assertEqual(launch.call_count,1 if kind=='test' else 0)

    def test_test_launcher_forces_one_file_at_a_time(self):
        self.assertEqual(guard.command_for('test',['node','--test','test/one.test.mjs']),
                         ['node','--test','--test-concurrency=1','test/one.test.mjs'])
        for args in (['node','--test','--test-concurrency=4'],
                     ['node','--test','--test-concurrency','2'],['npm','test']):
            with self.assertRaises(guard.GuardError):guard.command_for('test',args)

    def test_stop_signals_only_verified_owned_identities(self):
        tree=guard.OwnedTree(500)
        tree.observe([proc(500,1,500),proc(501,500,501),proc(800,1,800)])
        signals=[]
        guard.signal_owned(tree,[proc(500,1,500),proc(501,1,900,start='reused'),proc(800,1,800)],
                           15,lambda pid,sig:signals.append((pid,sig)))
        self.assertEqual(signals,[(500,15)])

    def test_ps_parser_does_not_collect_command_arguments(self):
        parsed=guard.parse_processes('500 1 500 1024 3.5 Fri Oct 16 12:00:00 2026 /usr/bin/python\n')
        self.assertEqual(parsed[0]['rss_bytes'],1048576)
        self.assertEqual(parsed[0]['start'],'Fri Oct 16 12:00:00 2026')
        self.assertNotIn('command',parsed[0])

    def test_checkpoint_never_marks_resource_stop_complete(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            guard.checkpoint(root,{'status':'stopped_resource','completed':False,'reason':'tree_rss'})
            import json
            self.assertFalse(json.loads((root/'checkpoint.json').read_text())['completed'])

    def test_unsettled_job_blocks_next_launch_before_any_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);guard.put(root/'active.json',{'settled':False})
            from types import SimpleNamespace
            args=SimpleNamespace(kind='backup',command=['python3','review.py'])
            with patch.object(guard,'system_sample') as sample,patch.object(guard,'execution_hold',return_value=False):
                with self.assertRaisesRegex(guard.GuardError,'unsettled'):
                    guard.run_job(args,root)
                sample.assert_not_called()

    def test_hold_refuses_every_child_kind_before_launch(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            for kind,cmd in [('test',['node','--test']),('backup',['python3','copy.py']),('hash',['python3','hash.py']),('review',['node','--test'])]:
                with patch.object(guard,'execution_hold',return_value=True),patch.object(guard.subprocess,'Popen') as launch:
                    with self.assertRaisesRegex(guard.GuardError,'hold'):
                        guard.run_job(SimpleNamespace(kind=kind,command=cmd),Path(folder))
                    launch.assert_not_called()

    def test_cleanup_reaps_owned_root_before_declaring_descendants_unsettled(self):
        tree=guard.OwnedTree(500);tree.observe([proc(500,1,500)])
        class Child:
            reaped=False
            def poll(self):self.reaped=True;return -15
        child=Child()
        with patch.object(guard,'processes',side_effect=lambda:[] if child.reaped else [proc(500,1,500)]), \
             patch.object(guard,'signal_owned'),patch.object(guard.time,'sleep'):
            self.assertTrue(guard.cleanup(tree,child))

    def test_cancelled_or_expired_preflight_never_launches_a_child(self):
        from types import SimpleNamespace
        sample={'total_bytes':10000,'available_percent':70,'pressure':'normal',
                'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}
        for reason in ('interrupted','wall_time_budget'):
            with tempfile.TemporaryDirectory() as folder:
                handlers={}
                def install(sig,handler):
                    if callable(handler):handlers[sig]=handler
                def preflight():
                    if reason=='interrupted':handlers[guard.signal.SIGINT](guard.signal.SIGINT,None)
                    return sample
                args=SimpleNamespace(kind='backup',command=['python3','copy.py'],max_seconds=1,sample_seconds=3)
                clock=iter((0,)) if reason=='wall_time_budget' else None
                with patch.object(guard,'execution_hold',return_value=False), \
                     patch.object(guard.signal,'signal',side_effect=install), \
                     patch.object(guard,'system_sample',side_effect=preflight), \
                     patch.object(guard,'processes',return_value=[]), \
                     patch.object(guard.subprocess,'Popen',side_effect=AssertionError('child_launched')) as launch, \
                     patch.object(guard.time,'monotonic',side_effect=(lambda:next(clock,2)) if clock else (lambda:0)):
                    self.assertEqual(guard.run_job(args,Path(folder)),124 if reason=='wall_time_budget' else 75)
                    launch.assert_not_called()
                import json
                state=json.loads((Path(folder)/'active.json').read_text())
                self.assertEqual(state['reason'],reason)
                self.assertFalse(state['completed']);self.assertTrue(state['settled'])

    def _run(self,folder,rows,samples,child,**patches):
        """One guarded ``hash`` job over scripted process listings and system samples."""
        from types import SimpleNamespace
        args=SimpleNamespace(kind='hash',command=['git','status'],max_seconds=60,sample_seconds=2)
        with patch.object(guard,'execution_hold',return_value=False), \
             patch.object(guard,'system_sample',side_effect=samples), \
             patch.object(guard,'processes',side_effect=rows), \
             patch.object(guard.subprocess,'Popen',return_value=child), \
             patch.object(guard.time,'sleep'):
            code=guard.run_job(args,Path(folder))
        return code,guard.json.loads((Path(folder)/'active.json').read_text())

    SAMPLE={'total_bytes':10000,'available_percent':70,'pressure':'normal',
            'swap_bytes':0,'load_per_cpu':0,'cpu_count':4}

    def test_two_failed_observations_in_a_row_do_not_stop_the_run(self):
        from types import SimpleNamespace
        lost=guard.GuardError('monitor_unavailable')
        alive=[proc(500,1,500)]
        # preflight, sample, two failures (process list, then system sample), recovery, exit.
        rows=iter([[],alive,lost,alive,alive,[]])
        samples=iter([self.SAMPLE,self.SAMPLE,lost,self.SAMPLE,self.SAMPLE])
        def step(source):
            value=next(source)
            if isinstance(value,Exception):raise value
            return value
        polls=iter([None,None,0])
        child=SimpleNamespace(pid=500,poll=lambda:next(polls))
        with tempfile.TemporaryDirectory() as folder, patch.object(guard,'cleanup') as cleanup:
            code,state=self._run(folder,lambda:step(rows),lambda:step(samples),child)
            cleanup.assert_not_called()
        self.assertEqual(code,0)
        self.assertEqual((state['status'],state['settled'],state['monitorFailures']),('passed',True,2))

    def test_three_failed_observations_in_a_row_stop_and_settle_the_tree(self):
        from types import SimpleNamespace
        lost=guard.GuardError('monitor_unavailable')
        alive=[proc(500,1,500),proc(501,500,501)]
        killed=[]
        state={'listing':iter([[],alive,lost,lost,lost])}
        def rows():
            # Loop listings first; cleanup then sees the tree until both are signalled.
            try:value=next(state['listing'])
            except StopIteration:return [] if len(killed)>=2 else alive
            if isinstance(value,Exception):raise value
            return value
        child=SimpleNamespace(pid=500,poll=lambda:None)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(guard.os,'kill',side_effect=lambda pid,sig:killed.append((pid,sig))):
            code,saved=self._run(folder,rows,lambda:self.SAMPLE,child)
        self.assertEqual(code,75)
        self.assertEqual((saved['status'],saved['reason'],saved['settled'],saved['monitorFailures']),
                         ('stopped','monitor_unavailable',True,3))
        self.assertEqual(sorted(killed),[(500,guard.signal.SIGTERM),(501,guard.signal.SIGTERM)])

    def _guarded(self,folder,rows,child,clock,patches=(),argv=None):
        """A guarded ``hash`` job, through ``run_job`` or, with ``argv``, ``main``.

        Returns the exit code, the saved active record (None if never written),
        the ``guardResult`` records and the raw stdout.
        """
        import contextlib,io
        from types import SimpleNamespace
        args=SimpleNamespace(kind='hash',command=['git','status'],max_seconds=60,sample_seconds=2)
        out=io.StringIO()
        with patch.object(guard,'execution_hold',return_value=False), \
             patch.object(guard,'system_sample',return_value=self.SAMPLE), \
             patch.object(guard,'processes',side_effect=rows), \
             patch.object(guard.subprocess,'Popen',side_effect=lambda *_a,**_k:child.launch()), \
             patch.object(guard.os,'kill'),patch.object(guard.time,'sleep'), \
             patch.object(guard.time,'monotonic',side_effect=clock), \
             patch.object(guard,'state_root',return_value=Path(folder)), \
             contextlib.ExitStack() as stack,contextlib.redirect_stdout(out):
            for target,name,value in patches:
                stack.enter_context(patch.object(target,name,side_effect=value))
            if argv is None:code=guard.run_job(args,Path(folder))
            else:
                with patch.object(sys,'argv',['development_guard.py',*argv]):code=guard.main()
        raw=out.getvalue()
        active=Path(folder)/'active.json'
        saved=guard.json.loads(active.read_text()) if active.exists() else None
        results=[guard.json.loads(line) for line in raw.splitlines() if '"guardResult"' in line]
        return code,saved,results,raw

    class _Child:
        """A fake child that writes a partial line to the shared stdout when launched."""
        def __init__(self,code=None):self.pid=500;self.launched=False;self.code=code;self.launches=0
        def launch(self):
            self.launched=True;self.launches+=1;sys.stdout.write('partial child output');return self
        def poll(self):return self.code

    def assert_last_line_is_the_result(self,raw,results):
        lines=raw.splitlines()
        self.assertEqual(len(results),1,raw)
        self.assertEqual(guard.json.loads(lines[-1]),results[0])
        self.assertEqual(results[0]['guardResult'],1)
        return results[0]

    def test_time_limit_stop_exits_124_with_a_stopped_record_on_stdout(self):
        child=self._Child();listings=iter([[],[proc(500,1,500)]])
        with tempfile.TemporaryDirectory() as folder:
            # The clock reads 0 until the child launches, then past the 60 s limit;
            # cleanup then finds the tree gone.
            code,saved,results,raw=self._guarded(folder,lambda:next(listings,[]),child,
                                                 lambda:61 if child.launched else 0)
            checkpoint=guard.json.loads(Path(results[-1]['record']).read_text())
        self.assertEqual(code,124)
        line=self.assert_last_line_is_the_result(raw,results)
        # The child's unterminated line stays its own line, before the result.
        self.assertEqual(raw.splitlines()[-2],'partial child output')
        self.assertEqual((line['status'],line['completed'],line['reason'],line['settled']),
                         ('stopped',False,'wall_time_budget',True))
        self.assertEqual((line['elapsedSeconds'],line['maxSeconds'],line['launched'],line['recordSaved']),
                         (61,60,True,True))
        self.assertEqual(line['record'],str(Path(saved['run'])/'checkpoint.json'))
        self.assertEqual((saved['status'],saved['reason'],saved['settled']),('stopped','wall_time_budget',True))
        self.assertEqual((checkpoint['reason'],checkpoint['settled']),('wall_time_budget',True))

    def test_cleanup_failure_keeps_the_time_limit_reason_and_code(self):
        child=self._Child();alive=[proc(500,1,500)];listings=iter([[]])
        def refuse(_pid,_sig):raise PermissionError(1,'not permitted')
        with tempfile.TemporaryDirectory() as folder:
            code,saved,results,raw=self._guarded(folder,lambda:next(listings,alive),child,
                                                 lambda:61 if child.launched else 0,
                                                 patches=[(guard.os,'kill',refuse)])
        self.assertEqual(code,124)
        line=self.assert_last_line_is_the_result(raw,results)
        self.assertEqual((line['status'],line['reason'],line['settled'],line['cleanupError']),
                         ('stopped','wall_time_budget',False,'PermissionError'))
        self.assertEqual((saved['reason'],saved['settled'],saved['cleanupError']),
                         ('wall_time_budget',False,'PermissionError'))

    def test_interrupted_run_exits_75_with_a_stopped_record_on_stdout(self):
        child=self._Child();handlers={}
        def install(sig,handler):
            if callable(handler):handlers.setdefault(sig,handler)
        listings=iter([[],[proc(500,1,500)]])
        def rows():
            value=next(listings,[])
            # The stop request arrives during the first observation of the running child.
            if child.launched and value:handlers[guard.signal.SIGINT](guard.signal.SIGINT,None)
            return value
        with tempfile.TemporaryDirectory() as folder:
            code,saved,results,raw=self._guarded(folder,rows,child,lambda:0,
                                                 patches=[(guard.signal,'signal',install)])
        self.assertEqual(code,75)
        line=self.assert_last_line_is_the_result(raw,results)
        self.assertEqual((line['status'],line['completed'],line['reason'],line['settled']),
                         ('stopped',False,'interrupted',True))
        self.assertEqual((line['elapsedSeconds'],line['maxSeconds']),(0,60))
        self.assertEqual((saved['status'],saved['reason']),('stopped','interrupted'))

    def test_a_probe_cut_short_by_the_deadline_is_the_time_limit(self):
        def expire(argv,**kwargs):raise guard.subprocess.TimeoutExpired(argv,kwargs['timeout'])
        cases=[(2,124,'wall_time_budget'),(60,75,'monitor_unavailable')]
        for max_seconds,expected,reason in cases:
            with tempfile.TemporaryDirectory() as folder:
                from types import SimpleNamespace
                args=SimpleNamespace(kind='hash',command=['git','status'],max_seconds=max_seconds,sample_seconds=2)
                import contextlib,io
                out=io.StringIO()
                # The preflight probe times out: within 3 s of the deadline that is the
                # run's own limit; earlier it is a lost monitor.
                with patch.object(guard,'execution_hold',return_value=False), \
                     patch.object(guard,'system_sample',side_effect=lambda:guard.read_command(['probe'])), \
                     patch.object(guard.subprocess,'run',side_effect=expire), \
                     patch.object(guard.subprocess,'Popen',side_effect=AssertionError('child_launched')), \
                     contextlib.redirect_stdout(out):
                    code=guard.run_job(args,Path(folder))
                saved=guard.json.loads((Path(folder)/'active.json').read_text())
            self.assertEqual(code,expected,reason)
            self.assertEqual((saved['status'],saved['reason'],saved['settled']),('stopped',reason,True))
            results=[guard.json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual([(r['status'],r['reason'],r['launched']) for r in results],[('stopped',reason,False)])

    def test_a_probe_timeout_is_the_time_limit_only_when_the_deadline_ended_it(self):
        # (deadline, clock before the probe, clock when the timeout comes back, timeout, reason)
        cases=[(None,None,None,3,'monitor_unavailable'),           # no deadline: a lost monitor
               (3.5,0.0,3.0,3,'monitor_unavailable'),              # the deadline is still ahead
               (3.0,0.0,3.0,3,'wall_time_budget'),                 # a tie counts as the deadline
               (3.2,0.0,3.3,3,'wall_time_budget')]                 # the deadline passed before it returned
        for deadline,before,after,timeout,reason in cases:
            seen=[];clock=iter([before,after])
            def expire(argv,**kwargs):
                seen.append(kwargs['timeout']);raise guard.subprocess.TimeoutExpired(argv,kwargs['timeout'])
            with patch.object(guard,'PROBE_DEADLINE',deadline), \
                 patch.object(guard.time,'monotonic',side_effect=lambda:next(clock)), \
                 patch.object(guard.subprocess,'run',side_effect=expire):
                with self.assertRaisesRegex(guard.GuardError,f'^{reason}$'):
                    guard.read_command(['/bin/ps'])
            self.assertEqual(seen,[timeout],(deadline,after))

    def test_sampler_ends_at_the_deadline_and_stops_124_without_a_sample(self):
        import contextlib,io
        argv=['development_guard.py','--sample-only','--max-seconds','3','--sample-seconds','2']
        for samples in (1,0):
            calls=[]
            def sample():
                # The deadline cuts the probe after ``samples`` good samples.
                if len(calls)>=samples:raise guard.GuardError('wall_time_budget')
                calls.append(1);return self.SAMPLE
            with tempfile.TemporaryDirectory() as folder:
                out=io.StringIO()
                with patch.object(sys,'argv',argv),patch.object(guard,'state_root',return_value=Path(folder)), \
                     patch.object(guard,'system_sample',side_effect=sample), \
                     patch.object(guard,'processes',return_value=[proc(os.getpid(),1,1)]), \
                     patch.object(guard.time,'sleep'),contextlib.redirect_stdout(out):
                    code=guard.main()
                results=[guard.json.loads(line) for line in out.getvalue().splitlines() if '"guardResult"' in line]
                self.assertEqual(len(results),1)
                saved=guard.json.loads(Path(results[0]['record']).read_text())
            self.assertEqual(code,0 if samples else 124)
            expected=('passed',True,samples) if samples else ('stopped',False,0)
            self.assertEqual((results[0]['status'],results[0]['completed'],results[0]['samples']),expected)
            self.assertEqual((saved['status'],saved['samples']),(expected[0],samples))

    def _two_requests(self,failing_write,timed_out=False):
        """A first request whose record writes fail as ``failing_write`` says, then
        a second request on the same state root with working writes."""
        real_put=guard.put;child=self._Child(code=0)
        # Preflight, the running child, then its tree is gone: the root identity was seen.
        listings=iter([[],[proc(500,1,500)]])
        def put(path,value):
            if failing_write(Path(path).name,value):raise OSError(28,'No space left on device')
            return real_put(path,value)
        argv=['--kind','hash','--','git','status']
        with tempfile.TemporaryDirectory() as folder:
            # A timed-out run reads 0 until the child launches, then past main's 900 s default.
            clock=(lambda:901 if child.launched else 0) if timed_out else (lambda:0)
            first=self._guarded(folder,lambda:next(listings,[]),child,clock,
                                patches=[(guard,'put',put)],argv=argv)
            checkpoint=guard.json.loads(Path(first[2][-1]['record']).read_text())
            second=self._guarded(folder,lambda:[],child,lambda:0,argv=argv)
        return child,first,checkpoint,second

    def test_a_finished_child_whose_records_fail_is_a_guard_failure(self):
        for target in ('checkpoint.json','active.json'):
            child,(code,saved,results,raw),checkpoint,(code2,_saved2,results2,_raw2)=self._two_requests(
                lambda name,value,target=target:name==target and value.get('status')=='passed')
            self.assertEqual(code,75,target)
            line=self.assert_last_line_is_the_result(raw,results)
            self.assertNotIn('refused',raw,target)
            self.assertEqual((line['status'],line['completed'],line['reason'],line['childExitCode'],line['launched'],
                              line['recordSaved'],line['recordError']),
                             ('stopped',False,'record_write_failed',0,True,False,[target.split('.')[0]+':OSError']),target)
            self.assertNotIn('exitCode',line)
            # The active record is settled only after the checkpoint is saved: it
            # stays at the running record, so the next request is refused.
            self.assertEqual((saved['status'],saved['settled']),('running',False),target)
            self.assertEqual(checkpoint['status'],'running' if target=='checkpoint.json' else 'passed',target)
            self.assertEqual((code2,[(r['status'],r['reason']) for r in results2]),
                             (75,[('refused','previous_job_unsettled_review_checkpoint')]),target)
            self.assertEqual(child.launches,1,target)

    def test_record_failures_keep_a_decided_stop_and_stop_a_running_child(self):
        # A time-limit stop whose final writes fail keeps its reason and code.
        child,(code,saved,results,raw),_checkpoint,(code2,_s,results2,_r)=self._two_requests(
            lambda name,value:value.get('status')=='stopped',timed_out=True)
        self.assertEqual(code,124)
        line=self.assert_last_line_is_the_result(raw,results)
        self.assertEqual((line['status'],line['reason'],line['recordSaved'],line['launched']),
                         ('stopped','wall_time_budget',False,True))
        self.assertEqual((saved['status'],saved['settled']),('running',False))
        self.assertEqual((code2,results2[-1]['reason']),(75,'previous_job_unsettled_review_checkpoint'))
        # A failed write while the child runs stops it as record_write_failed.
        child,(code,saved,results,raw),_checkpoint,_second=self._two_requests(
            lambda name,value:value.get('status') in ('running','stopped'))
        self.assertEqual(code,75)
        line=self.assert_last_line_is_the_result(raw,results)
        self.assertEqual((line['status'],line['reason'],line['launched'],line['recordSaved']),
                         ('stopped','record_write_failed',True,False))
        self.assertEqual((saved['status'],saved['settled']),('preflight',False))
        self.assertEqual(child.launches,1)

    def test_a_failed_lease_release_joins_the_one_result(self):
        real_release=guard.Lease._release;calls=[]
        def release(lease,fd):
            real_release(lease,fd);calls.append(fd)
            if len(calls)==1:raise OSError(5,'Input/output error')
        child=self._Child(code=0);listings=iter([[],[proc(500,1,500)]])
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(guard.Lease,'_release',autospec=True,side_effect=release):
            code,saved,results,raw=self._guarded(folder,lambda:next(listings,[]),child,lambda:0,
                                                 argv=['--kind','hash','--','git','status'])
        self.assertEqual(code,0)
        line=self.assert_last_line_is_the_result(raw,results)
        self.assertEqual((line['status'],line['releaseError']),('passed',['lease:OSError']))
        self.assertEqual((saved['status'],saved['settled']),('passed',True))

    def test_the_last_marker_rule_and_its_limit(self):
        """Callers take the last ``guardResult`` line; it holds for trusted commands only."""
        def last_marked(raw):
            return [guard.json.loads(line) for line in raw.splitlines() if '"guardResult"' in line][-1]
        child=self._Child(code=0);listings=iter([[],[proc(500,1,500)]])
        with tempfile.TemporaryDirectory() as folder:
            code,saved,results,raw=self._guarded(folder,lambda:next(listings,[]),child,lambda:0)
            record=guard.json.loads(Path(results[0]['record']).read_text())
        self.assertEqual(code,0)
        # A descendant's ordinary log after the result: the rule still finds the guard's record.
        late=raw+'late descendant log\n'
        self.assertEqual(late.splitlines()[-1],'late descendant log')
        self.assertEqual(last_marked(late),results[0])
        # A descendant that prints the reserved marker after it is outside the
        # contract: the rule picks the forgery, and only the run's record file
        # still holds the guard's own result.
        forged=late+guard.json.dumps({'guardResult':1,'status':'failed','exitCode':1})+'\n'
        self.assertEqual(last_marked(forged)['status'],'failed')
        self.assertEqual((record['status'],record['exitCode'],saved['record']),('passed',0,results[0]['record']))

    def test_a_started_sampler_stops_with_its_record_and_restores_the_deadline(self):
        import contextlib,io
        argv=['development_guard.py','--sample-only','--max-seconds','3','--sample-seconds','2']
        real_checkpoint=guard.checkpoint
        cases=[('probe',1,'monitor_unavailable',True),('write',1,'record_write_failed',False)]
        for case,samples,reason,record_saved in cases:
            calls=[]
            def sample(case=case):
                # One good sample, then the monitor is lost (or the deadline ends a normal run).
                if calls:raise guard.GuardError('monitor_unavailable' if case=='probe' else 'wall_time_budget')
                calls.append(1);return self.SAMPLE
            def write(root,value,case=case):
                if case=='write' and 'samples' in value:raise OSError(28,'No space left on device')
                return real_checkpoint(root,value)
            with tempfile.TemporaryDirectory() as folder:
                out=io.StringIO()
                with patch.object(sys,'argv',argv),patch.object(guard,'state_root',return_value=Path(folder)), \
                     patch.object(guard,'system_sample',side_effect=sample), \
                     patch.object(guard,'checkpoint',side_effect=write), \
                     patch.object(guard,'processes',return_value=[proc(os.getpid(),1,1)]), \
                     patch.object(guard.time,'sleep'),contextlib.redirect_stdout(out):
                    code=guard.main()
                    deadline=guard.PROBE_DEADLINE
                raw=out.getvalue()
                results=[guard.json.loads(line) for line in raw.splitlines() if '"guardResult"' in line]
                saved=guard.json.loads(Path(results[0]['record']).read_text())
            self.assertEqual(code,75,case)
            self.assertIsNone(deadline,case)
            self.assertNotIn('refused',raw,case)
            self.assertEqual(len(results),1,case)
            self.assertEqual((results[0]['status'],results[0]['reason'],results[0]['samples'],results[0]['recordSaved']),
                             ('stopped',reason,samples,record_saved),case)
            # The on-disk record is the final one, or the first one when the final write failed.
            self.assertEqual(saved.get('status'),'stopped' if record_saved else None,case)

    def test_busy_held_and_invalid_requests_are_refused_with_75(self):
        import contextlib,io
        cases=[('busy',['--kind','hash','--','git','status'],'development_job_busy'),
               ('hold',['--kind','hash','--','git','status'],'work_remains_on_hold'),
               ('hold_list',['--kind','hash','--','git','status'],'invalid_development_hold'),
               ('kind',['--kind','typo','--','git','status'],'invalid_arguments'),
               ('seconds',['--max-seconds','typo','--','git','status'],'invalid_arguments')]
        for case,argv,reason in cases:
            with tempfile.TemporaryDirectory() as folder:
                root=Path(folder)/'guard';out=io.StringIO()
                checkout=Path(folder)/'checkout';(checkout/'scripts').mkdir(parents=True)
                (checkout/'.development-hold.json').write_text('[]' if case=='hold_list' else '{"hold": %s}'
                                                                % ('true' if case=='hold' else 'false'))
                with contextlib.ExitStack() as stack:
                    if case=='busy':stack.enter_context(guard.Lease(root))
                    stack.enter_context(patch.object(sys,'argv',['development_guard.py',*argv]))
                    stack.enter_context(patch.object(guard,'state_root',return_value=root))
                    stack.enter_context(patch.object(guard,'__file__',str(checkout/'scripts/development_guard.py')))
                    stack.enter_context(patch.object(guard.subprocess,'Popen',side_effect=AssertionError('child_launched')))
                    stack.enter_context(contextlib.redirect_stdout(out))
                    stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                    code=guard.main()
                self.assertEqual(code,75,case)
                lines=[guard.json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                self.assertEqual(lines,[{'status':'refused','completed':False,'reason':reason,'guardResult':1}],case)
                self.assertFalse((root/'active.json').exists(),case)

    def test_a_malformed_sample_counts_as_a_failed_observation(self):
        from types import SimpleNamespace
        bad=dict(self.SAMPLE,pressure='unknown')
        alive=[proc(500,1,500)]
        rows=iter([[],alive,alive,[]])
        polls=iter([None,0])
        child=SimpleNamespace(pid=500,poll=lambda:next(polls))
        args=SimpleNamespace(kind='backup',command=['python3','copy.py'],max_seconds=60,sample_seconds=2)
        with tempfile.TemporaryDirectory() as folder, patch.object(guard,'execution_hold',return_value=False), \
             patch.object(guard,'system_sample',side_effect=[self.SAMPLE,bad,self.SAMPLE,self.SAMPLE]), \
             patch.object(guard,'processes',side_effect=lambda:next(rows)), \
             patch.object(guard.subprocess,'Popen',return_value=child), \
             patch.object(guard.time,'sleep'), patch.object(guard,'cleanup') as cleanup:
            self.assertEqual(guard.run_job(args,Path(folder)),0)
            cleanup.assert_not_called()
            state=guard.json.loads((Path(folder)/'active.json').read_text())
        self.assertEqual((state['status'],state['monitorFailures']),('passed',1))

    def test_only_the_full_suite_may_ask_for_two_or_three_files_at_a_time(self):
        for form in (['--test-concurrency=3'],['--test-concurrency','2']):
            args=['node','--test',*form,'one.test.mjs']
            self.assertEqual(guard.command_for('test',args,True),args)
            with self.assertRaises(guard.GuardError):guard.command_for('test',args)
            with self.assertRaises(guard.GuardError):guard.command_for('model-test',args,False)
        for form in (['--test-concurrency=4'],['--test-concurrency','0'],['--test-concurrency=x']):
            with self.assertRaises(guard.GuardError):
                guard.command_for('test',['node','--test',*form],True)
        self.assertEqual(guard.command_for('test',['node','--test','--test-concurrency=3','a'],True,1),
                         ['node','--test','--test-concurrency=1','a'])
        self.assertEqual(guard.command_for('test',['node','--test','--test-concurrency','2','a'],True,1),
                         ['node','--test','--test-concurrency','1','a'])
        self.assertEqual([guard.test_concurrency(c) for c in (
            ['node','--test','--test-concurrency=3'],['node','--test','--test-concurrency','2'],
            ['node','--test'])],[3,2,1])
        # Duplicate --test-concurrency / --test_concurrency flags (attached, separated, or mixed) are always refused.
        duplicate_forms=(
            ['--test-concurrency=1','--test-concurrency=3'],
            ['--test-concurrency=1','--test-concurrency','3'],
            ['--test-concurrency','1','--test-concurrency=3'],
            ['--test-concurrency','1','--test-concurrency','2'],
            ['--test-concurrency=2','--test-concurrency=2'],
            ['--test-concurrency=3','--test_concurrency=3'],
            ['--test-concurrency=1','--test_concurrency','3'],
            ['--test_concurrency=1','--test-concurrency=3'],
            ['--test_concurrency','1','--test-concurrency','3'],
            ['--test_concurrency=2','--test_concurrency=2'],
            ['--test-concurrency','--test_concurrency=3'],
        )
        for flags in duplicate_forms:
            cmd=['node','--test',*flags,'one.test.mjs']
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(guard.GuardError,'duplicate_test_concurrency'):
                    guard.command_for('test',cmd,True)
                with self.assertRaisesRegex(guard.GuardError,'duplicate_test_concurrency'):
                    guard.test_concurrency(cmd)
                for pressure,overrides in (
                    ('critical',{'available_percent':80,'load_per_cpu':0.0}),
                    ('warning',{'available_percent':25,'load_per_cpu':0.1}),
                    ('warning',{'available_percent':40,'load_per_cpu':0.9}),
                    ('normal',{'available_percent':70,'load_per_cpu':0.0}),
                ):
                    with tempfile.TemporaryDirectory() as folder:
                        with self.assertRaisesRegex(guard.GuardError,'duplicate_test_concurrency'):
                            self._full(folder,pressure,cmd,sample_overrides=overrides)
                        self.assertEqual(list(Path(folder).iterdir()),[])
        # Node underscore alias --test_concurrency (equals and split) is normalized and capped identically.
        self.assertEqual(
            guard.command_for('test',['node','--test','--test_concurrency=3','one.test.mjs'],True),
            ['node','--test','--test-concurrency=3','one.test.mjs'])
        self.assertEqual(
            guard.command_for('test',['node','--test','--test_concurrency','2','one.test.mjs'],True),
            ['node','--test','--test-concurrency','2','one.test.mjs'])
        self.assertEqual(guard.test_concurrency(['node','--test','--test_concurrency=3']),3)
        self.assertEqual(guard.test_concurrency(['node','--test','--test_concurrency','2']),2)
        for form in (['--test_concurrency=3'],['--test_concurrency','2'],
                     ['--no-test-concurrency'],['--no_test_concurrency'],
                     ['--test_concurrency=0'],['--test_concurrency=4'],
                     ['--test_concurrency','--','one.test.mjs']):
            with self.subTest(refused_form=form):
                with self.assertRaisesRegex(guard.GuardError,'test_concurrency_must_be_one'):
                    guard.command_for('test',['node','--test',*form],False)
        for bad_full in (['--no-test-concurrency'],['--no_test_concurrency'],
                         ['--test_concurrency=0'],['--test_concurrency=4'],
                         ['--test_concurrency','--test','one.test.mjs'],
                         ['--test_concurrency','--','one.test.mjs']):
            with self.subTest(bad_full=bad_full):
                with self.assertRaisesRegex(guard.GuardError,'test_concurrency_must_be_one'):
                    guard.command_for('test',['node','--test',*bad_full],True)
        # CLI boundaries: option values, -- separator, and fail-closed positional ambiguity.
        self.assertEqual(
            guard.command_for('test',['node','--test','--test-name-pattern','foo','--test_concurrency=3','a.mjs'],True,2),
            ['node','--test','--test-name-pattern','foo','--test-concurrency=2','a.mjs'])
        self.assertEqual(
            guard.command_for('test',['node','--test','-r','./preload.mjs','--test_concurrency','3','a.mjs'],True,1),
            ['node','--test','-r','./preload.mjs','--test-concurrency','1','a.mjs'])
        self.assertEqual(
            guard.command_for('test',['node','--test','--test_concurrency=3','--','a.mjs'],True,2),
            ['node','--test','--test-concurrency=2','--','a.mjs'])
        self.assertEqual(
            guard.command_for('test',['node','--test','--','--test_concurrency=3','a.mjs'],True,1),
            ['node','--test','--test-concurrency=1','--','--test_concurrency=3','a.mjs'])
        self.assertEqual(
            guard.command_for('test',['node','--test','--test-name-pattern=--test_concurrency=3','a.mjs'],True,1),
            ['node','--test','--test-concurrency=1','--test-name-pattern=--test_concurrency=3','a.mjs'])
        with self.assertRaisesRegex(guard.GuardError,'test_concurrency_must_be_one'):
            guard.command_for('test',['node','--test','a.mjs','--test_concurrency=3'],True)
        with self.assertRaisesRegex(guard.GuardError,'test_concurrency_must_be_one'):
            guard.command_for('test',['node','--test','--unknown-opt','val','--test_concurrency=3','a.mjs'],True)
        with self.assertRaisesRegex(guard.GuardError,'duplicate_test_concurrency'):
            guard.command_for('test',['node','--test','--test-concurrency=1','a.mjs','--test_concurrency=3'],True)
        for bad_test_pos in (['node','--','--test','a.mjs'],['node','a.mjs','--test']):
            with self.assertRaisesRegex(guard.GuardError,'test_requires_direct_node_test'):
                guard.command_for('test',bad_test_pos,True)
        # Single separated and underscore forms rewrite accurately under normal, warning, and critical.
        for pressure,overrides,applied in (
            ('normal',{'available_percent':70,'load_per_cpu':0.0},3),
            ('critical',{'available_percent':80,'load_per_cpu':0.0},1),
            ('warning',{'available_percent':25,'load_per_cpu':0.1},2),
            ('warning',{'available_percent':40,'load_per_cpu':0.9},1),
        ):
            for raw_flags,expected_flags in (
                (['--test-concurrency','3'],['--test-concurrency',str(applied)]),
                (['--test_concurrency=3'],[f'--test-concurrency={applied}']),
                (['--test_concurrency','3'],['--test-concurrency',str(applied)]),
                (['--test-name-pattern','probe','--test_concurrency=3'],
                 ['--test-name-pattern','probe',f'--test-concurrency={applied}']),
            ):
                with self.subTest(pressure=pressure,raw_flags=raw_flags,applied=applied), \
                     tempfile.TemporaryDirectory() as folder:
                    code,launch,state=self._full(
                        folder,pressure,['node','--test',*raw_flags,'one.test.mjs'],
                        sample_overrides=overrides)
                    self.assertEqual(code,0)
                    self.assertEqual(launch.call_args.args[0],
                                     ['node','--test',*expected_flags,'one.test.mjs'])
                    self.assertEqual((state['testConcurrencyRequested'],state['testConcurrency']),(3,applied))
                    self.assertEqual(launch.call_args.kwargs['env']['MEMVANE_TEST_CONCURRENCY_APPLIED'],str(applied))

    def _full(self,folder,pressure,command,exclusive=True,kind='test',
              sample_overrides=None,env_overrides=None):
        from types import SimpleNamespace
        child=SimpleNamespace(pid=500,poll=lambda:0)
        args=SimpleNamespace(kind=kind,command=command,max_seconds=60,sample_seconds=2,
                             exclusive=exclusive)
        sample=dict(self.SAMPLE,pressure=pressure,**(sample_overrides or {}))
        env_patch={**{k:v for k,v in os.environ.items() if k not in ('MEMVANE_MODULE_CONCURRENCY','MEMVANE_SCALE_TESTS')},
                   **(env_overrides or {})}
        with patch.dict(os.environ,env_patch,clear=True), \
             patch.object(guard,'execution_hold',return_value=False), \
             patch.object(guard,'system_sample',return_value=sample), \
             patch.object(guard,'processes',side_effect=[[],[proc(500,1,500)],[]]), \
             patch.object(guard.subprocess,'Popen',return_value=child) as launch, \
             patch.object(guard.time,'sleep'):
            code=guard.run_job(args,Path(folder))
        name='active.json' if exclusive else 'active-test-slot-0.json'
        return code,launch,guard.json.loads((Path(folder)/name).read_text())

    def test_the_full_suite_scales_file_concurrency_on_pressure_available_and_load_boundaries(self):
        cases=[
            ('critical',{'available_percent':80,'load_per_cpu':0.0},3,1),
            ('critical',{'available_percent':10,'load_per_cpu':0.0},3,1),
            ('normal',{'available_percent':19.9,'load_per_cpu':0.0},3,1),
            ('normal',{'available_percent':20,'load_per_cpu':2.0},3,3),
            ('normal',{'available_percent':20,'load_per_cpu':2.0},2,2),
            ('warning',{'available_percent':19.9,'load_per_cpu':0.0},3,1),
            ('warning',{'available_percent':20,'load_per_cpu':0.0},3,2),
            ('warning',{'available_percent':20,'load_per_cpu':2.5},3,2),
            ('warning',{'available_percent':34.9,'load_per_cpu':2.5},3,2),
            ('warning',{'available_percent':20,'load_per_cpu':2.5},1,1),
            ('warning',{'available_percent':34.9,'load_per_cpu':0.1},2,2),
            ('warning',{'available_percent':35,'load_per_cpu':0.75},3,3),
            ('warning',{'available_percent':35,'load_per_cpu':0.75},2,2),
            ('warning',{'available_percent':35,'load_per_cpu':0.76},3,1),
            ('warning',{'available_percent':70,'load_per_cpu':0.751},3,1),
            ('warning',{'available_percent':70,'load_per_cpu':0.0},3,3),
        ]
        for pressure,overrides,requested,applied in cases:
            command=['node','--test',f'--test-concurrency={requested}','one.test.mjs']
            with self.subTest(pressure=pressure,overrides=overrides,requested=requested), \
                 tempfile.TemporaryDirectory() as folder:
                code,launch,state=self._full(folder,pressure,command,sample_overrides=overrides)
                self.assertEqual(code,0)
                self.assertEqual(launch.call_args.args[0],
                                 ['node','--test',f'--test-concurrency={applied}','one.test.mjs'])
                self.assertEqual((state['testConcurrencyRequested'],state['testConcurrency'],
                                  state['pressure']),(requested,applied,pressure))
                self.assertEqual(launch.call_args.kwargs['env']['MEMVANE_TEST_CONCURRENCY_APPLIED'],
                                 str(applied))
        # Malformed or unknown baseline fields stay serial.
        for bad in (None,{},{'pressure':'unknown','available_percent':70,'load_per_cpu':0.0},
                    {'pressure':'normal','available_percent':None,'load_per_cpu':0.0},
                    {'pressure':'normal','available_percent':True,'load_per_cpu':0.0},
                    {'pressure':'normal','available_percent':float('nan'),'load_per_cpu':0.0},
                    {'pressure':'warning','available_percent':40,'load_per_cpu':None},
                    {'pressure':'warning','available_percent':40,'load_per_cpu':float('nan')}):
            self.assertEqual(guard.test_concurrency_budget(bad),1)
            self.assertEqual(guard.applied_test_concurrency('test',3,bad,full=True),1)

    def test_module_concurrency_couples_with_file_budget_and_never_offsets_limits(self):
        for raw,expected in ((None,1),('',1),('0',1),('-1',1),('abc',1),('2.5',1),
                             ('1',1),('2',2),('3',3),('9',3)):
            self.assertEqual(guard.parse_module_concurrency(raw),expected)
        # (pressure, overrides, req_file, req_mod, exp_file, exp_mod, exp_slot_budget, exclusive, kind)
        cases=[
            ('normal',{'available_percent':70,'load_per_cpu':0.0},1,'3',1,3,None,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},1,'2',1,2,None,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},1,None,1,1,None,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},2,'3',2,3,3,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},3,'3',3,3,3,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},3,'1',3,1,None,True,'test'),
            ('warning',{'available_percent':25,'load_per_cpu':2.0},1,'3',1,2,None,True,'test'),
            ('warning',{'available_percent':25,'load_per_cpu':2.0},3,'3',2,2,2,True,'test'),
            ('warning',{'available_percent':35,'load_per_cpu':0.75},1,'3',1,3,None,True,'test'),
            ('warning',{'available_percent':35,'load_per_cpu':0.75},3,'3',3,3,3,True,'test'),
            ('warning',{'available_percent':40,'load_per_cpu':0.80},1,'3',1,1,None,True,'test'),
            ('warning',{'available_percent':40,'load_per_cpu':0.80},3,'3',1,1,None,True,'test'),
            ('critical',{'available_percent':80,'load_per_cpu':0.0},1,'3',1,1,None,True,'test'),
            ('critical',{'available_percent':80,'load_per_cpu':0.0},3,'3',1,1,None,True,'test'),
            ('normal',{'available_percent':19.9,'load_per_cpu':0.0},1,'3',1,1,None,True,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},1,'3',1,1,None,False,'test'),
            ('normal',{'available_percent':70,'load_per_cpu':0.0},1,'3',1,1,None,True,'model-test'),
        ]
        for pressure,overrides,req_file,req_mod,exp_file,exp_mod,exp_slot,exclusive,kind in cases:
            command=['node','--test',f'--test-concurrency={req_file}','one.test.mjs']
            # Inherited stale slot env must always be stripped unless this run starts a broker.
            env_overrides={
                guard.MODULE_SLOT_SOCKET_ENV:'/tmp/stale-slot.sock',
                guard.MODULE_SLOT_BUDGET_ENV:'9',
            }
            if req_mod is not None:env_overrides['MEMVANE_MODULE_CONCURRENCY']=req_mod
            with self.subTest(pressure=pressure,overrides=overrides,req_file=req_file,
                              req_mod=req_mod,exclusive=exclusive,kind=kind), \
                 tempfile.TemporaryDirectory() as folder:
                code,launch,state=self._full(folder,pressure,command,exclusive=exclusive,kind=kind,
                                             sample_overrides=overrides,env_overrides=env_overrides)
                self.assertEqual(code,0)
                env=launch.call_args.kwargs['env']
                self.assertEqual(env['MEMVANE_TEST_CONCURRENCY_APPLIED'],str(exp_file))
                self.assertEqual(env['MEMVANE_MODULE_CONCURRENCY'],str(exp_mod))
                self.assertEqual((state['testConcurrency'],state['moduleConcurrency'],
                                  state['moduleSlotBudget']),
                                 (exp_file,exp_mod,exp_slot))
                if exp_slot is None:
                    self.assertNotIn(guard.MODULE_SLOT_SOCKET_ENV,env)
                    self.assertNotIn(guard.MODULE_SLOT_BUDGET_ENV,env)
                    self.assertLessEqual(exp_file*exp_mod,3)
                else:
                    self.assertEqual(env[guard.MODULE_SLOT_BUDGET_ENV],str(exp_slot))
                    self.assertNotEqual(env[guard.MODULE_SLOT_SOCKET_ENV],'/tmp/stale-slot.sock')
                    self.assertFalse(Path(env[guard.MODULE_SLOT_SOCKET_ENV]).exists(),
                                     'broker socket must be removed when run_job exits')
        # If broker creation fails, guard falls back to static file * module <= budget.
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(guard,'ModuleSlotBroker',side_effect=OSError('no unix socket')):
            code,launch,state=self._full(
                folder,'normal',['node','--test','--test-concurrency=3','one.test.mjs'],
                exclusive=True,kind='test',
                sample_overrides={'available_percent':70,'load_per_cpu':0.0},
                env_overrides={'MEMVANE_MODULE_CONCURRENCY':'3'})
            self.assertEqual(code,0)
            env=launch.call_args.kwargs['env']
            self.assertEqual((env['MEMVANE_TEST_CONCURRENCY_APPLIED'],env['MEMVANE_MODULE_CONCURRENCY']),('3','1'))
            self.assertNotIn(guard.MODULE_SLOT_SOCKET_ENV,env)
            self.assertIsNone(state['moduleSlotBudget'])
        # Scale runs (MEMVANE_SCALE_TESTS=1) stay serial 1 x 1 even under inherited MEMVANE_MODULE_CONCURRENCY=3.
        with tempfile.TemporaryDirectory() as folder:
            code,launch,state=self._full(
                folder,'normal',['node','--test','--test-concurrency=1','tests/e2e/sync-profile-scale.test.mjs'],
                exclusive=True,kind='test',
                sample_overrides={'available_percent':70,'load_per_cpu':0.0},
                env_overrides={'MEMVANE_SCALE_TESTS':'1','MEMVANE_MODULE_CONCURRENCY':'3'})
            self.assertEqual(code,0)
            env=launch.call_args.kwargs['env']
            self.assertEqual((env['MEMVANE_TEST_CONCURRENCY_APPLIED'],env['MEMVANE_MODULE_CONCURRENCY']),('1','1'))
            self.assertEqual((state['testConcurrency'],state['moduleConcurrency'],state['moduleSlotBudget']),(1,1,None))
            self.assertNotIn(guard.MODULE_SLOT_SOCKET_ENV,env)

    def test_module_slot_broker_requires_explicit_release_and_faults_on_lost_holder(self):
        import selectors,socket
        def read_line(sock):
            buf=b''
            while b'\n' not in buf:
                chunk=sock.recv(64)
                if not chunk:break
                buf+=chunk
            return buf
        def connect_to(path,clients):
            c=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            c.settimeout(10)
            c.connect(path)
            clients.append(c)
            return c
        # 1. Baseline 3 cap, fragmented RELEASE\n, pre-grant CANCEL\n and waiter EOF.
        with tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
            broker=guard.ModuleSlotBroker(3,base_dir=base)
            sock_path=broker.socket_path
            clients=[]
            try:
                c1=connect_to(sock_path,clients);c2=connect_to(sock_path,clients)
                c3=connect_to(sock_path,clients);c4=connect_to(sock_path,clients)
                c5=connect_to(sock_path,clients)
                self.assertEqual(read_line(c1),b'GRANT\n')
                self.assertEqual(read_line(c2),b'GRANT\n')
                self.assertEqual(read_line(c3),b'GRANT\n')
                sel=selectors.DefaultSelector()
                sel.register(c4,selectors.EVENT_READ);sel.register(c5,selectors.EVENT_READ)
                try:self.assertEqual(sel.select(0),[])
                finally:sel.close()
                self.assertEqual(broker.peak_active,3)
                # Raw close of an ungranted waiter is safe (never spawned Python).
                c5.close()
                # Fragmented RELEASE\n does not free slot until newline completes.
                c1.sendall(b'REL')
                sel=selectors.DefaultSelector();sel.register(c4,selectors.EVENT_READ)
                try:self.assertEqual(sel.select(0.05),[])
                finally:sel.close()
                self.assertIsNone(broker.fault())
                c1.sendall(b'EASE\n')
                self.assertEqual(read_line(c1),b'ACK\n')
                self.assertEqual(read_line(c4),b'GRANT\n')
                self.assertEqual(broker.peak_active,3)
                self.assertEqual(broker.total_grants,4)
                # Pre-spawn CANCEL\n on a granted holder cleanly frees slot for a queued waiter.
                c6=connect_to(sock_path,clients)
                c2.sendall(b'CANCEL\n')
                self.assertEqual(read_line(c2),b'ACK\n')
                self.assertEqual(read_line(c6),b'GRANT\n')
                for c in (c3,c4,c6):
                    c.sendall(b'RELEASE\n')
                    self.assertEqual(read_line(c),b'ACK\n')
                self.assertIsNone(broker.fault())
                self.assertFalse(broker.fault_event.is_set())
            finally:
                for c in clients:
                    try:c.close()
                    except OSError:pass
                broker.close()
            self.assertFalse(Path(sock_path).exists())

        # 2. Holder raw EOF (SIGKILL) faults broker, refuses waiter grant, notifies other holders.
        for partial in (b'',b'REL'):
            with self.subTest(partial=partial), tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
                broker=guard.ModuleSlotBroker(2,base_dir=base)
                clients=[]
                try:
                    h1=connect_to(broker.socket_path,clients)
                    h2=connect_to(broker.socket_path,clients)
                    waiter=connect_to(broker.socket_path,clients)
                    self.assertEqual(read_line(h1),b'GRANT\n')
                    self.assertEqual(read_line(h2),b'GRANT\n')
                    if partial:h1.sendall(partial)
                    h1.close()
                    self.assertTrue(broker.wait_fault(5.0))
                    self.assertEqual(broker.fault(),'slot_holder_lost')
                    self.assertEqual(read_line(waiter),b'FAULT slot_holder_lost\n')
                    self.assertEqual(read_line(h2),b'FAULT slot_holder_lost\n')
                    self.assertEqual(broker.total_grants,2)
                    late=connect_to(broker.socket_path,clients)
                    self.assertEqual(read_line(late),b'FAULT slot_holder_lost\n')
                finally:
                    for c in clients:
                        try:c.close()
                        except OSError:pass
                    broker.close()

        # 3. Explicit FAULT from a holder (e.g. cleanup error) halts broker and notifies peers.
        with tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
            broker=guard.ModuleSlotBroker(2,base_dir=base)
            clients=[]
            try:
                h1=connect_to(broker.socket_path,clients)
                h2=connect_to(broker.socket_path,clients)
                waiter=connect_to(broker.socket_path,clients)
                self.assertEqual(read_line(h1),b'GRANT\n')
                self.assertEqual(read_line(h2),b'GRANT\n')
                h1.sendall(b'FAULT home_cleanup_failed\n')
                self.assertTrue(broker.wait_fault(5.0))
                self.assertEqual(broker.fault(),'slot_holder_fault:home_cleanup_failed')
                self.assertEqual(read_line(h1),b'FAULT slot_holder_fault:home_cleanup_failed\n')
                self.assertEqual(read_line(h2),b'FAULT slot_holder_fault:home_cleanup_failed\n')
                self.assertEqual(read_line(waiter),b'FAULT slot_holder_fault:home_cleanup_failed\n')
            finally:
                for c in clients:
                    try:c.close()
                    except OSError:pass
                broker.close()

        # 4. Broker selector failure notifies active holder and sets fault_event.
        with tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
            broker=guard.ModuleSlotBroker(2,base_dir=base)
            clients=[]
            try:
                h1=connect_to(broker.socket_path,clients)
                self.assertEqual(read_line(h1),b'GRANT\n')
                broker._sel.close()
                if broker._wake_w is not None:
                    try:broker._wake_w.send(b'w')
                    except OSError:pass
                self.assertTrue(broker.wait_fault(10.0))
                self.assertEqual(broker.fault(),'slot_broker_error')
                self.assertEqual(read_line(h1),b'FAULT slot_broker_error\n')
            finally:
                for c in clients:
                    try:c.close()
                    except OSError:pass
                broker.close()

        # 5. Normal EAGAIN/BlockingIOError on accept() drains cleanly without faulting.
        import errno
        with tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
            broker=guard.ModuleSlotBroker(1,base_dir=base)
            clients=[]
            try:
                class EagainOnce:
                    def __init__(self,real):
                        self.real=real
                        self.eagain_injected=False
                    def accept(self):
                        if not self.eagain_injected:
                            self.eagain_injected=True
                            raise OSError(errno.EAGAIN,'transient eagain')
                        return self.real.accept()
                    def close(self):
                        self.real.close()
                wrapper=EagainOnce(broker._server)
                broker._server=wrapper
                c1=connect_to(broker.socket_path,clients)
                # After transient EAGAIN the next select wakes and accepts normally.
                self.assertEqual(read_line(c1),b'GRANT\n')
                self.assertTrue(wrapper.eagain_injected)
                self.assertIsNone(broker.fault())
                self.assertFalse(broker.fault_event.is_set())
                self.assertTrue(broker._thread.is_alive())
                c1.sendall(b'RELEASE\n')
                self.assertEqual(read_line(c1),b'ACK\n')
            finally:
                for c in clients:
                    try:c.close()
                    except OSError:pass
                broker.close()

        # 6. Real OSError (EMFILE) on accept() faults immediately, wakes holders/waiters/pending,
        # stops the broker thread without spinning, and closes the listener.
        with tempfile.TemporaryDirectory(prefix='mvb-',dir='/tmp') as base:
            broker=guard.ModuleSlotBroker(1,base_dir=base)
            clients=[]
            try:
                active=connect_to(broker.socket_path,clients)
                self.assertEqual(read_line(active),b'GRANT\n')
                queued=connect_to(broker.socket_path,clients)
                # Wait until queued is registered in broker._waiters before injecting EMFILE.
                deadline=guard.time.monotonic()+10.0
                with selectors.DefaultSelector() as wait_sel:
                    while broker.waiting_count()<1 and guard.time.monotonic()<deadline:
                        wait_sel.select(0.01)
                self.assertEqual(broker.waiting_count(),1)

                class FailedAccept:
                    def __init__(self,real):
                        self.real=real
                        self.calls=0
                    def accept(self):
                        self.calls+=1
                        raise OSError(errno.EMFILE,'injected accept failure')
                    def close(self):
                        self.real.close()

                failed=FailedAccept(broker._server)
                broker._server=failed
                pending=connect_to(broker.socket_path,clients)
                self.assertTrue(broker.wait_fault(10.0))
                broker._thread.join(timeout=10.0)
                self.assertFalse(broker._thread.is_alive())
                self.assertEqual(failed.calls,1)
                self.assertEqual(broker.fault(),'slot_broker_error')
                self.assertTrue(broker.fault_event.is_set())
                self.assertEqual(read_line(active),b'FAULT slot_broker_error\n')
                self.assertEqual(read_line(queued),b'FAULT slot_broker_error\n')
                # Unaccepted pending client wakes promptly via closed listener (EOF or reset, never hangs).
                try:
                    pending_data=pending.recv(64)
                except OSError:
                    pending_data=b''
                self.assertEqual(pending_data,b'')
            finally:
                for c in clients:
                    try:c.close()
                    except OSError:pass
                broker.close()

    def test_run_job_stops_and_settles_owned_tree_on_broker_accept_emfile(self):
        import errno,socket
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            killed=[]
            alive=[proc(500,1,500),proc(501,500,500)]
            calls={'n':0}
            def rows():
                calls['n']+=1
                if calls['n']==1:return []
                return [] if len(killed)>=2 else alive
            broker_ref={}
            orig_broker=guard.ModuleSlotBroker
            class CapturingBroker(orig_broker):
                def __init__(self,*a,**kw):
                    super().__init__(*a,**kw)
                    broker_ref['broker']=self
            class FailedAccept:
                def __init__(self,real):
                    self.real=real
                    self.calls=0
                def accept(self):
                    self.calls+=1
                    raise OSError(errno.EMFILE,'injected accept failure')
                def close(self):
                    self.real.close()
            def fake_popen(_cmd,**kwargs):
                sock_path=kwargs['env'][guard.MODULE_SLOT_SOCKET_ENV]
                broker=broker_ref['broker']
                active=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                pending=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                active.settimeout(10);pending.settimeout(10)
                try:
                    active.connect(sock_path)
                    self.assertEqual(active.recv(16),b'GRANT\n')
                    failed=FailedAccept(broker._server)
                    broker._server=failed
                    broker_ref['failed']=failed
                    pending.connect(sock_path)
                    self.assertTrue(broker.wait_fault(10.0))
                    self.assertEqual(active.recv(64),b'FAULT slot_broker_error\n')
                    try:pending_data=pending.recv(64)
                    except OSError:pending_data=b''
                    self.assertEqual(pending_data,b'')
                finally:
                    for s in (active,pending):
                        try:s.close()
                        except OSError:pass
                return SimpleNamespace(pid=500,poll=lambda:None)
            args=SimpleNamespace(
                kind='test',exclusive=True,
                command=['node','--test','--test-concurrency=2','one.test.mjs'],
                max_seconds=60,sample_seconds=2)
            env_patch={k:v for k,v in os.environ.items()
                       if k not in ('MEMVANE_MODULE_CONCURRENCY','MEMVANE_SCALE_TESTS')}
            env_patch['MEMVANE_MODULE_CONCURRENCY']='2'
            with patch.dict(os.environ,env_patch,clear=True), \
                 patch.object(guard,'ModuleSlotBroker',CapturingBroker), \
                 patch.object(guard,'execution_hold',return_value=False), \
                 patch.object(guard,'system_sample',return_value=self.SAMPLE), \
                 patch.object(guard,'processes',side_effect=rows), \
                 patch.object(guard.subprocess,'Popen',side_effect=fake_popen), \
                 patch.object(guard.os,'kill',side_effect=lambda pid,sig:killed.append((pid,sig))), \
                 patch.object(guard.time,'sleep'):
                code=guard.run_job(args,Path(folder))
            state=guard.json.loads((Path(folder)/'active.json').read_text())
            self.assertEqual(code,75)
            self.assertEqual((state['status'],state['reason'],state['settled']),
                             ('stopped','slot_broker_error',True))
            self.assertEqual(broker_ref['failed'].calls,1)
            self.assertEqual(sorted(killed),[(500,guard.signal.SIGTERM),(501,guard.signal.SIGTERM)])

    def test_run_job_stops_and_settles_owned_tree_when_slot_broker_faults(self):
        import socket
        from types import SimpleNamespace
        for action,expected_reason in (
            ('eof','slot_holder_lost'),
            ('fault','slot_holder_fault:descendant_stdio_open'),
        ):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as folder:
                killed=[]
                alive=[proc(500,1,500),proc(501,500,500)]
                calls={'n':0}
                def rows():
                    calls['n']+=1
                    if calls['n']==1:return []
                    return [] if len(killed)>=2 else alive
                def fake_popen(_cmd,**kwargs):
                    sock_path=kwargs['env'][guard.MODULE_SLOT_SOCKET_ENV]
                    c=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                    peer=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                    c.settimeout(5);peer.settimeout(5)
                    try:
                        c.connect(sock_path);peer.connect(sock_path)
                        self.assertEqual(c.recv(16),b'GRANT\n')
                        self.assertEqual(peer.recv(16),b'GRANT\n')
                        if action=='fault':
                            c.sendall(b'FAULT descendant_stdio_open\n')
                            c.recv(64)
                        c.close()
                        # Wait until the broker thread has processed the fault and notified peer.
                        self.assertEqual(peer.recv(64),f'FAULT {expected_reason}\n'.encode())
                    finally:
                        try:c.close()
                        except OSError:pass
                        try:peer.close()
                        except OSError:pass
                    return SimpleNamespace(pid=500,poll=lambda:None)
                args=SimpleNamespace(
                    kind='test',exclusive=True,
                    command=['node','--test','--test-concurrency=2','one.test.mjs'],
                    max_seconds=60,sample_seconds=2)
                env_patch={k:v for k,v in os.environ.items()
                           if k not in ('MEMVANE_MODULE_CONCURRENCY','MEMVANE_SCALE_TESTS')}
                env_patch['MEMVANE_MODULE_CONCURRENCY']='2'
                with patch.dict(os.environ,env_patch,clear=True), \
                     patch.object(guard,'execution_hold',return_value=False), \
                     patch.object(guard,'system_sample',return_value=self.SAMPLE), \
                     patch.object(guard,'processes',side_effect=rows), \
                     patch.object(guard.subprocess,'Popen',side_effect=fake_popen), \
                     patch.object(guard.os,'kill',side_effect=lambda pid,sig:killed.append((pid,sig))), \
                     patch.object(guard.time,'sleep'):
                    code=guard.run_job(args,Path(folder))
                state=guard.json.loads((Path(folder)/'active.json').read_text())
                self.assertEqual(code,75)
                self.assertEqual((state['status'],state['reason'],state['settled']),
                                 ('stopped',expected_reason,True))
                self.assertEqual(sorted(killed),[(500,guard.signal.SIGTERM),(501,guard.signal.SIGTERM)])

    def test_a_model_test_stays_one_file_at_a_time_even_when_exclusive(self):
        for form in (['--test-concurrency=3'],['--test-concurrency','2'],
                     ['--test_concurrency=3'],['--test_concurrency','2']):
            args=['node','--test',*form,'one.test.mjs']
            with self.assertRaises(guard.GuardError):guard.command_for('model-test',args,True)
            with tempfile.TemporaryDirectory() as folder:
                with self.assertRaises(guard.GuardError):
                    self._full(folder,'normal',args,kind='model-test')
                # Refused before the lease: no run record, nothing launched.
                self.assertEqual(list(Path(folder).iterdir()),[])
        # Scale runs with underscore alias also stay serial 1 x 1 with normalized argv.
        with tempfile.TemporaryDirectory() as folder:
            code,launch,state=self._full(
                folder,'normal',['node','--test','--test_concurrency=3','tests/e2e/sync-profile-scale.test.mjs'],
                exclusive=True,kind='test',
                sample_overrides={'available_percent':70,'load_per_cpu':0.0},
                env_overrides={'MEMVANE_SCALE_TESTS':'1','MEMVANE_MODULE_CONCURRENCY':'3'})
            self.assertEqual(code,0)
            self.assertEqual(launch.call_args.args[0],
                             ['node','--test','--test-concurrency=1','tests/e2e/sync-profile-scale.test.mjs'])
            self.assertEqual((state['testConcurrency'],state['moduleConcurrency'],state['moduleSlotBudget']),(1,1,None))

    def test_a_focused_test_stays_one_file_at_a_time(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(guard.GuardError):
                self._full(folder,'normal',['node','--test','--test-concurrency=3'],exclusive=False)
            code,launch,state=self._full(folder,'normal',['node','--test','one.test.mjs'],exclusive=False)
            self.assertEqual(launch.call_args.args[0],['node','--test','--test-concurrency=1','one.test.mjs'])
            self.assertEqual((state['testConcurrencyRequested'],state['testConcurrency']),(1,1))

    def _samples(self,folder):
        run=next((Path(folder)/'runs').iterdir())
        return [guard.json.loads(line) for line in (run/'samples.jsonl').read_text().splitlines()]

    def test_a_failed_observation_is_written_to_the_samples(self):
        from types import SimpleNamespace
        lost=guard.GuardError('monitor_unavailable')
        alive=[proc(500,1,500)]
        rows=iter([[],alive,alive,alive,[]])
        samples=iter([self.SAMPLE,self.SAMPLE,lost,self.SAMPLE,self.SAMPLE])
        def step(source):
            value=next(source)
            if isinstance(value,Exception):raise value
            return value
        polls=iter([None,None,0])
        child=SimpleNamespace(pid=500,poll=lambda:next(polls))
        with tempfile.TemporaryDirectory() as folder:
            code,state=self._run(folder,lambda:step(rows),lambda:step(samples),child)
            lines=self._samples(folder)
        self.assertEqual((code,state['monitorFailures']),(0,1))
        failed=[line for line in lines if line.get('monitor_failed')]
        self.assertEqual([(line['reason'],line['owned_count']) for line in failed],
                         [('monitor_unavailable',1)])
        self.assertEqual(len(lines),5)

    def test_five_failed_observations_in_the_last_ten_stop_the_run(self):
        from types import SimpleNamespace
        lost=guard.GuardError('monitor_unavailable')
        alive=[proc(500,1,500)]
        # Never three in a row: fail, fail, ok, repeated.
        pattern=[lost,lost,self.SAMPLE]*3
        samples=iter([self.SAMPLE,*pattern])
        def sample():
            value=next(samples)
            if isinstance(value,Exception):raise value
            return value
        listed=[]
        def rows():
            listed.append(1)
            return [] if len(listed)==1 else alive
        child=SimpleNamespace(pid=500,poll=lambda:None)
        with tempfile.TemporaryDirectory() as folder, patch.object(guard,'cleanup',return_value=True):
            code,state=self._run(folder,rows,sample,child)
            lines=self._samples(folder)
        self.assertEqual((code,state['status'],state['reason'],state['monitorFailures']),
                         (75,'stopped','monitor_unavailable',5))
        # The baseline, then fail fail ok fail fail ok fail: the fifth failure of seven samples.
        self.assertEqual([bool(line.get('monitor_failed')) for line in lines],
                         [False,True,True,False,True,True,False,True])

    def test_a_listed_tree_over_the_process_limit_stops_without_a_system_sample(self):
        from types import SimpleNamespace
        lost=guard.GuardError('monitor_unavailable')
        crowd=[proc(500,1,500)]+[proc(600+i,500,500) for i in range(guard.Policy().max_processes)]
        listed=[]
        def rows():
            listed.append(1)
            return [] if len(listed)==1 else crowd
        samples=iter([self.SAMPLE,lost])
        def sample():
            value=next(samples)
            if isinstance(value,Exception):raise value
            return value
        child=SimpleNamespace(pid=500,poll=lambda:None)
        with tempfile.TemporaryDirectory() as folder, patch.object(guard,'cleanup',return_value=True):
            code,state=self._run(folder,rows,sample,child)
        self.assertEqual((code,state['status'],state['reason'],state['monitorFailures']),
                         (75,'stopped','tree_process_count',1))

    def test_cleanup_reads_a_failed_listing_again_and_waits_for_a_slow_exit(self):
        tree=guard.OwnedTree(500);tree.observe([proc(500,1,500),proc(501,500,501)])
        alive=[proc(500,1,500),proc(501,500,501)]
        lost=guard.GuardError('monitor_unavailable')
        # A failed listing, TERM, still there, KILL, three more listings before it is gone.
        script=iter([lost,alive,alive,alive,alive,alive,alive,alive,alive,[proc(501,1,501)],[proc(501,1,501)],[]])
        calls=[]
        def rows():
            calls.append(1);value=next(script)
            if isinstance(value,Exception):raise value
            return value
        signals=[]
        class Child:
            pid=500
            def poll(self):return None
        with patch.object(guard,'processes',side_effect=rows),patch.object(guard.time,'sleep'), \
             patch.object(guard.os,'kill',side_effect=lambda pid,sig:signals.append((pid,sig))):
            self.assertTrue(guard.cleanup(tree,Child()))
        self.assertEqual(len(calls),12)
        self.assertEqual(sorted(signals),[(500,guard.signal.SIGKILL),(500,guard.signal.SIGTERM),
                                          (501,guard.signal.SIGKILL),(501,guard.signal.SIGTERM)])

    def test_cleanup_without_a_process_list_signals_only_the_unreaped_root(self):
        tree=guard.OwnedTree(500);tree.observe([proc(500,1,500),proc(501,500,501)])
        signals=[];waits=[]
        class Child:
            pid=500;code=None
            def poll(self):return self.code
            def wait(self,timeout=None):
                waits.append(timeout);self.code=-15;return self.code
        with patch.object(guard,'processes',side_effect=guard.GuardError('monitor_unavailable')), \
             patch.object(guard.time,'sleep'), \
             patch.object(guard.os,'kill',side_effect=lambda pid,sig:signals.append((pid,sig))):
            self.assertFalse(guard.cleanup(tree,Child()))
        self.assertEqual(signals,[(500,guard.signal.SIGTERM)])
        self.assertEqual(waits,[2])

    def test_a_reaped_root_gets_no_signal_when_the_process_list_is_unreadable(self):
        tree=guard.OwnedTree(500);tree.observe([proc(500,1,500)])
        class Child:
            pid=500
            def poll(self):return 0
        with patch.object(guard,'processes',side_effect=guard.GuardError('monitor_unavailable')), \
             patch.object(guard.time,'sleep'),patch.object(guard.os,'kill') as kill:
            self.assertFalse(guard.cleanup(tree,Child()))
            kill.assert_not_called()

    def test_the_budget_counts_awake_time_and_the_state_records_the_sleep(self):
        from types import SimpleNamespace
        alive=[proc(500,1,500)]
        rows=iter([[],alive,[]])
        child=SimpleNamespace(pid=500,poll=lambda:0)
        # 2,135 s asleep between the first and the last reading of the two clocks.
        clocks=iter([(100.0,1000.0)])
        def reading():return next(clocks,(120.0,3155.0))
        with tempfile.TemporaryDirectory() as folder, patch.object(guard,'sleep_clocks',side_effect=reading), \
             patch.object(guard.time,'monotonic',return_value=5.0):
            code,state=self._run(folder,lambda:next(rows),lambda:self.SAMPLE,child)
            first,*_,last=[guard.json.loads(line) for line in
                           (Path(state['run'])/'samples.jsonl').read_text().splitlines()]
        self.assertEqual((code,state['status'],state['sleptSeconds']),(0,'passed',2135.0))
        self.assertEqual(last['slept_seconds'],2135.0)
        self.assertNotIn('slept_seconds',first)

    def test_slept_seconds_is_absent_without_the_two_clocks(self):
        self.assertIsNone(guard.slept_seconds(None))
        with patch.object(guard,'sleep_clocks',return_value=None):
            self.assertIsNone(guard.slept_seconds((1.0,2.0)))
        with patch.object(guard,'sleep_clocks',return_value=(3.0,2.5)):
            self.assertEqual(guard.slept_seconds((1.0,2.0)),0.0)
        self.assertEqual(len(guard.sleep_clocks()),2)


if __name__=='__main__':unittest.main()
