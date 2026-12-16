import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory.adapters import _agent, _gates, runtime_environment
from factory.config import git
from factory.environment import ExecutionFailure, prepare
from factory.reliability import retire_repair, observe, report, sync, dispatch
from factory.store import Store
from factory.supervisor import Supervisor
from factory.worker import sanitize_result


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='factory-project with spaces-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        for args in (['init', '-b', 'main'], ['config', 'user.name', 'Test'],
                     ['config', 'user.email', 'test@local.invalid']):
            subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)
        (self.repo / '.gitignore').write_text('.venv/\ndependencies-ready\n')
        (self.repo / 'manifest.txt').write_text('synthetic dependencies v1')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'initial')
        self.job = {'id': 'synthetic', 'task_id': 'synthetic', 'stage': 'implementing',
                    'runtime': 'codex', 'worktree': str(self.repo), 'payload': {}}
        self.config = {'state_dir': str(self.root / 'state'), 'environment': {
            'fingerprint_files': ['manifest.txt'],
            'bootstrap_commands': [[sys.executable, '-c', "from pathlib import Path; Path('dependencies-ready').write_text('ready')"]],
            'checks': [[sys.executable, '-c', "from pathlib import Path; raise SystemExit(not Path('dependencies-ready').exists())"]],
        }}

    def prepare(self):
        return prepare(self.job, self.config, self.root, runtime_environment())

    def test_missing_system_dependency_never_starts_model_or_retry_loop(self):
        self.config['environment']['required_executables'] = ['synthetic-missing-ocr-tool']
        self.config['codex_executable'] = 'codex'
        attempt = self.root / 'attempt'
        attempt.mkdir()
        with patch('factory.adapters.run_agent') as model:
            with self.assertRaisesRegex(ExecutionFailure, 'environment_executable_missing'):
                _agent(self.job, self.config, attempt / 'result.json')
            model.assert_not_called()
        with Supervisor({'state_dir': self.config['state_dir']}, lambda *_: []) as supervisor:
            job = supervisor.store.enqueue('synthetic', self.repo, 'factory/synthetic')
            job = supervisor.store.update(job['id'], stage='testing', attempt_dir='attempt-1')
            supervisor._finish(job, {'status': 'failed', 'blocker': 'environment_executable_missing',
                                     'diagnostic': {'phase': 'preflight', 'command_index': 0}})
            result = supervisor.store.get(job['id'])
            self.assertEqual('blocked', result['stage'])
            self.assertEqual(0, result['fix_count'])
            self.assertEqual('testing', result['resume_stage'])

    def test_fresh_worktree_bootstraps_once_and_restart_reuses_verified_environment(self):
        self.prepare()
        receipt = next((self.root / 'state/environments').glob('*/receipt.json'))
        original = receipt.stat().st_mtime_ns
        self.prepare()
        self.assertEqual(original, receipt.stat().st_mtime_ns)
        # Receipt alone cannot mask removed dependencies.
        (self.repo / 'dependencies-ready').unlink()
        self.prepare()
        self.assertTrue((self.repo / 'dependencies-ready').exists())
        (self.repo / 'manifest.txt').write_text('synthetic dependencies v2')
        self.prepare()
        self.assertNotEqual(original, receipt.stat().st_mtime_ns)

    def test_explicit_python_creates_venv_in_path_with_spaces(self):
        self.config['environment']['python'] = sys.executable
        self.config['environment']['checks'] = [['{venv_python}', '-I', '-c', 'import sys; assert sys.version_info >= (3,11)']]
        self.config['environment']['bootstrap_commands'] = []
        env = self.prepare()
        self.assertEqual(str((self.repo / '.venv').resolve()), env['VIRTUAL_ENV'])
        self.assertEqual('', git(self.repo, 'status', '--porcelain'))

    def test_incompatible_existing_python_is_blocked_and_preserved(self):
        self.config['environment']['minimum_python'] = [99, 0]
        self.config['environment']['python'] = sys.executable
        with self.assertRaisesRegex(ExecutionFailure, 'environment_python_mismatch'):
            self.prepare()
        self.assertTrue((self.repo / '.venv/bin/python3').exists())

    def test_bad_bootstrap_and_symlink_environment_are_never_cached(self):
        self.config['environment']['bootstrap_commands'] = [[sys.executable, '-c', 'raise SystemExit(7)']]
        with self.assertRaises(ExecutionFailure) as found:
            self.prepare()
        self.assertEqual({'phase': 'bootstrap', 'command_index': 0, 'exit_code': 7}, found.exception.diagnostic)
        self.assertFalse(list((self.root / 'state/environments').glob('*/receipt.json')))
        (self.repo / '.venv').symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ExecutionFailure, 'environment_venv_unsafe'):
            self.prepare()

    def test_bootstrap_cannot_modify_source_or_fingerprint_symlink(self):
        self.config['environment']['bootstrap_commands'] = [[sys.executable, '-c', "from pathlib import Path; Path('manifest.txt').write_text('changed')"]]
        with self.assertRaisesRegex(ExecutionFailure, 'environment_modified_source'):
            self.prepare()
        (self.repo / 'manifest.txt').unlink()
        (self.repo / 'manifest.txt').symlink_to(self.repo / '.gitignore')
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_dependency_checks_cannot_modify_clean_or_already_dirty_source(self):
        for cached in (False, True):
            with self.subTest(cached=cached):
                if cached:
                    self.config['environment']['checks'] = [[sys.executable, '-c', 'pass']]
                    self.prepare()
                (self.repo / 'manifest.txt').write_text('already dirty')
                self.config['environment']['checks'] = [[sys.executable, '-c', "from pathlib import Path; Path('manifest.txt').write_text('mutated')"]]
                with self.assertRaisesRegex(ExecutionFailure, 'environment_modified_source'):
                    self.prepare()
                (self.repo / 'manifest.txt').write_text('synthetic dependencies v1')

    def test_cached_probe_cannot_mutate_source(self):
        probe = "from pathlib import Path; p=Path('dependencies-ready'); Path('manifest.txt').write_text('changed') if p.read_text() == 'mutate' else None"
        self.config['environment']['checks'] = [[sys.executable, '-c', probe]]
        self.prepare()
        (self.repo / 'dependencies-ready').write_text('mutate')
        with self.assertRaisesRegex(ExecutionFailure, 'environment_modified_source'):
            self.prepare()

    def test_retest_recovery_preserves_revision_and_requires_fresh_gates_and_review(self):
        store = Store(self.root / 'state')
        job = store.enqueue('retest', self.repo, 'factory/retest')
        revision = git(self.repo, 'rev-parse', 'HEAD')
        store.update(job['id'], stage='failed', resume_stage='fixing', revision=revision,
                     blocker='agent_process_failed', tests_passed=True, reviewed_revision=revision)
        resumed = store.resume(job['id'], retest=True)
        self.assertEqual('testing', resumed['stage'])
        self.assertEqual(revision, resumed['revision'])
        self.assertFalse(resumed['tests_passed'])
        self.assertEqual('', resumed['reviewed_revision'])
        store.update(job['id'], stage='failed', resume_stage='fixing', review_result='changes_requested')
        with self.assertRaisesRegex(ValueError, 'retest_requires_unreviewed_test_failure'):
            store.resume(job['id'], retest=True)
        store.update(job['id'], review_result='')
        (self.repo / 'manifest.txt').write_text('uncommitted')
        with self.assertRaisesRegex(ValueError, 'retest_revision_changed'):
            store.resume(job['id'], retest=True)

    def test_environment_repair_cli_accepts_completed_pid_but_refuses_live_process(self):
        from factory.cli import main
        config = {**self.config, 'repo': str(self.repo), 'runtime': 'codex', 'integration_policy': 'disabled'}
        path = self.root / 'config.json'
        path.write_text(json.dumps(config))
        store = Store(config['state_dir'])
        job = store.enqueue('cli-repair', self.repo, 'factory/cli-repair')
        store.update(job['id'], stage='blocked', resume_stage='testing', pid=99999999, process_identity='old')
        args = ['factory', '--config', str(path), 'prepare-environment', job['id']]
        with patch('sys.argv', args), patch('builtins.print'):
            main()
        store.update(job['id'], pid=os.getpid())
        with patch('sys.argv', args), patch('factory.cli.process_matches', return_value=True):
            with self.assertRaisesRegex(ValueError, 'environment_repair_requires_stopped_job'):
                main()

    def test_gate_failure_contains_only_safe_context(self):
        del self.config['environment']
        self.config['quality_gates'] = [[sys.executable, '-c', "print('synthetic-private-value'); raise SystemExit(9)"]]
        self.job.update(stage='testing', revision=git(self.repo, 'rev-parse', 'HEAD'))
        self.job['payload'] = {'base_revision': self.job['revision']}
        attempt = self.root / 'attempt'
        attempt.mkdir()
        with self.assertRaises(ExecutionFailure) as found:
            _gates(self.job, self.config, attempt / 'result.json')
        self.assertEqual({'phase': 'quality_gate', 'command_index': 0, 'exit_code': 9}, found.exception.diagnostic)
        self.assertNotIn('private', str(found.exception))

    def test_agent_process_missing_result_and_reported_failure_are_distinct(self):
        attempt = self.root / 'attempt'
        attempt.mkdir()
        config = {'codex_executable': 'codex'}
        with patch('factory.adapters.run_agent', return_value=subprocess.CompletedProcess([], 12)):
            with self.assertRaisesRegex(ExecutionFailure, 'agent_process_failed') as found:
                _agent(self.job, config, attempt / 'result.json')
            self.assertEqual(12, found.exception.diagnostic['exit_code'])
        with patch('factory.adapters.run_agent', return_value=subprocess.CompletedProcess([], 0)):
            with self.assertRaisesRegex(ExecutionFailure, 'agent_result_missing'):
                _agent(self.job, config, attempt / 'result.json')
        def failed(*args, **kwargs):
            raw = {'status': 'failed', 'question': 'synthetic-private', 'failure_kind': 'verification_failed'}
            (attempt / 'native-result.json').write_text(json.dumps(raw))
            return subprocess.CompletedProcess([], 0)
        with patch('factory.adapters.run_agent', side_effect=failed):
            _agent(self.job, config, attempt / 'result.json')
        result = json.loads((attempt / 'result.json').read_text())
        self.assertEqual({'status': 'failed', 'blocker': 'agent_reported_failure',
                          'diagnostic': {'phase': 'agent', 'exit_code': 0, 'failure_kind': 'verification_failed'}}, result)
        self.assertEqual(result, sanitize_result(result))
        result['diagnostic']['failure_kind'] = 'synthetic-private'
        self.assertNotIn('failure_kind', sanitize_result(result)['diagnostic'])
        self.assertFalse((attempt / 'native-result.json').exists())


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = {'state_dir': str(self.root / 'state'), 'reliability_tracker_repo': str(self.root / 'factory-tracker')}
        subprocess.run(['git', 'init', '-q', self.config['reliability_tracker_repo']], check=True)
        self.store = Store(self.config['state_dir'])
        self.job = self.store.enqueue('test', self.root, 'factory/test')
        self.job.update(stage='testing', attempt_dir='attempt-1')
        self.failure = {'status': 'failed', 'blocker': 'environment_executable_missing',
                        'diagnostic': {'phase': 'preflight', 'command_index': 0, 'stderr': 'synthetic-private'}}

    def test_feedback_survives_restart_deduplicates_completion_and_records_recurrence(self):
        observe(self.store, self.job, self.failure)
        observe(Store(self.config['state_dir']), self.job, self.failure)
        first = report(self.config)['incidents'][0]
        self.assertEqual(1, first['occurrences'])
        self.assertNotIn('synthetic-private', json.dumps(first))
        self.job['attempt_dir'] = 'attempt-2'
        observe(self.store, self.job, self.failure)
        self.assertEqual(2, report(self.config)['incidents'][0]['occurrences'])
        observe(self.store, self.job, {'status': 'completed'})
        self.assertIsNotNone(report(self.config)['incidents'][0]['recovered_at'])
        self.job['attempt_dir'] = 'attempt-3'
        observe(self.store, self.job, self.failure)
        self.assertIsNone(report(self.config)['incidents'][0]['recovered_at'])

    def test_multi_project_feedback_reuses_tracker_task_after_export_crash(self):
        observe(self.store, self.job, self.failure)
        other = Store(self.root / 'other')
        second = {**self.job, 'id': 'other-job'}
        observe(other, second, self.failure)
        self.config['reliability_sources'] = [str(self.root / 'other')]
        issues, calls = [], []
        def bd(config, action, *args, **kwargs):
            self.assertEqual(str(Path(self.config['reliability_tracker_repo']).resolve()), config['repo'])
            calls.append((action, args))
            if action == 'show':
                return [issue for issue in issues if args == ('--id=' + issue['id'],)]
            if action == 'list':
                self.assertIn('--all', args)
                self.assertIn('--has-metadata-key=factory_reliability_key', args)
                return issues
            if action == 'create':
                metadata = json.loads(next(a.split('=', 1)[1] for a in args if a.startswith('--metadata=')))
                issue = {'id': 'repair-1', 'status': 'open', 'metadata': metadata}
                issues.append(issue)
                return issue
            if action == 'update' and args[1].startswith('--set-metadata'):
                issues[0]['metadata']['factory_reliability'] = args[2].split('=', 1)[1]
            if action == 'update' and args[1] == '--status=open':
                issues[0]['status'] = 'open'
        self.assertEqual(1, sync(self.config, bd)['updated'])
        self.assertEqual(0, sync(self.config, bd)['updated'])
        index_path = self.root / 'state/reliability/beads-index.json'
        old_index = json.loads(index_path.read_text())
        for entry in old_index.values():
            entry.pop('tracker_repo')
        index_path.write_text(json.dumps(old_index))
        issues[0]['status'] = 'closed'
        self.assertEqual(1, sync(self.config, bd)['updated'])
        self.assertNotIn(('update', ('repair-1', '--status=open')), calls)
        for attempt in ('attempt-2', 'attempt-3'):
            self.job['attempt_dir'] = attempt
            observe(self.store, self.job, self.failure)
            if attempt == 'attempt-3':
                index_path.unlink()
            else:
                issues[0]['status'] = 'closed'
            self.assertEqual(1, sync(self.config, bd)['updated'])
        self.assertEqual(2, sum(action == 'show' for action, _ in calls))
        self.assertEqual(5, sum(action == 'list' for action, _ in calls))
        self.assertNotIn('search', [action for action, _ in calls])
        self.assertIn(('update', ('repair-1', '--status=open')), calls)
        self.assertEqual(1, sum(action == 'create' for action, _ in calls))
        values = [args[-1] for action, args in calls if action == 'update']
        self.assertIn('"projects": 2', values[0])
        self.assertNotIn('synthetic-private', str(calls))

    def test_incomplete_tracker_scan_never_creates_incident(self):
        observe(self.store, self.job, self.failure)
        incident = report(self.config)['incidents'][0]
        issue = {'id': 'existing', 'status': 'open', 'metadata': {
            'factory_reliability_key': incident['signature'],
        }}

        with patch('factory.reliability.TRACKER_SCAN_LIMIT', 2):
            for result, error in (([issue, issue], RuntimeError), ({}, RuntimeError),
                                  ([{'id': 'existing'}], ValueError),
                                  (RuntimeError('tracker_operation_failed'), RuntimeError)):
                with self.subTest(result=result):
                    def bd(config, action, *args, **kwargs):
                        self.assertEqual('list', action)
                        self.assertIn('--limit=2', args)
                        if isinstance(result, Exception):
                            raise result
                        return result

                    with self.assertRaises(error):
                        sync(self.config, bd)

    def test_stale_index_uses_canonical_issue_after_empty_full_text_search(self):
        observe(self.store, self.job, self.failure)
        key = report(self.config)['incidents'][0]['signature']
        path = self.root / 'state/reliability/beads-index.json'
        path.parent.mkdir()
        path.write_text(json.dumps({key: {'task_id': 'stale'}}))
        canonical = {'id': 'canonical', 'status': 'closed', 'metadata': {'factory_reliability_key': key}}
        duplicate = {**canonical, 'id': 'duplicate'}
        calls = []

        def bd(config, action, *args, **kwargs):
            calls.append((action, args))
            if action == 'show':
                return [{'id': 'stale', 'status': 'open'}]
            if action == 'search':
                return []
            if action == 'list':
                self.assertFalse(any(arg.startswith('--label') for arg in args))
                return [{**duplicate, 'dependencies': [
                    {'depends_on_id': 'canonical', 'type': 'duplicates'}
                ]}, canonical]
            self.assertEqual('update', action)
            self.assertEqual('canonical', args[0])

        self.assertEqual(1, sync(self.config, bd)['updated'])
        self.assertNotIn('search', [action for action, _ in calls])
        self.assertEqual('canonical', json.loads(path.read_text())[key]['task_id'])

    def test_missing_canonical_issue_does_not_block_unrelated_incidents(self):
        observe(self.store, self.job, self.failure)
        self.job['attempt_dir'] = 'attempt-2'
        observe(self.store, self.job, {**self.failure, 'blocker': 'agent_process_failed'})
        missing, present = sorted(i['signature'] for i in report(self.config)['incidents'])
        duplicate = {'id': 'duplicate', 'status': 'closed', 'metadata': {'factory_reliability_key': missing}}
        canonical = {'id': 'present', 'status': 'open', 'metadata': {'factory_reliability_key': present}}
        path = self.root / 'state/reliability/beads-index.json'
        path.parent.mkdir()
        path.write_text(json.dumps({missing: {'task_id': 'duplicate'}}))

        def bd(config, action, *args, **kwargs):
            if action == 'show':
                return [{**duplicate, 'dependencies': [
                    {'id': 'some-other-issue', 'dependency_type': 'duplicates'}
                ]}]
            if action == 'list':
                return [{**duplicate, 'dependencies': [
                    {'depends_on_id': 'some-other-issue', 'type': 'duplicates'}
                ]}, canonical]
            self.assertEqual('update', action)
            self.assertEqual('present', args[0])

        outcome = sync(self.config, bd)
        self.assertEqual('partially_synced', outcome['status'])
        self.assertEqual(1, outcome['unresolved_canonical_issues'])
        self.assertEqual(1, outcome['updated'])

    def test_tracker_summary_prevents_reopening_after_index_loss(self):
        observe(self.store, self.job, self.failure)
        key = report(self.config)['incidents'][0]['signature']
        existing = {'id': 'existing', 'status': 'open', 'metadata': {'factory_reliability_key': key}}
        actions = []

        def bd(config, action, *args, **kwargs):
            if action in ('list', 'show'):
                return [existing]
            self.assertEqual('update', action)
            actions.append(args[1])
            if args[1].startswith('--set-metadata'):
                existing['metadata']['factory_reliability'] = args[2].split('=', 1)[1]

        sync(self.config, bd)
        existing['status'] = 'closed'
        (self.root / 'state/reliability/beads-index.json').unlink()
        sync(self.config, bd)
        self.assertNotIn('--status=open', actions)

        self.job['attempt_dir'] = 'new-occurrence'
        observe(self.store, self.job, self.failure)
        sync(self.config, bd)
        self.assertIn('--status=open', actions)

    def test_duplicate_export_prevents_false_recurrence_after_remapping(self):
        observe(self.store, self.job, self.failure)
        key = report(self.config)['incidents'][0]['signature']
        original = {'id': 'original', 'status': 'open', 'metadata': {'factory_reliability_key': key}}
        canonical = {'id': 'canonical', 'status': 'closed', 'metadata': {'factory_reliability_key': key}}
        intermediary = {'id': 'intermediary', 'status': 'closed', 'metadata': {'factory_reliability_key': key},
                        'dependencies': [{'type': 'duplicates', 'depends_on_id': 'canonical'}]}
        issues = [original]
        actions = []

        def bd(config, action, *args, **kwargs):
            if action == 'list':
                return issues
            if action == 'show':
                return [issue for issue in issues if args == ('--id=' + issue['id'],)]
            self.assertEqual('update', action)
            actions.append(args[:2])
            if args[1] == '--set-metadata':
                matched = next(issue for issue in issues if issue['id'] == args[0])
                matched['metadata']['factory_reliability'] = args[2].split('=', 1)[1]

        sync(self.config, bd)
        original.update(status='closed', dependencies=[{'type': 'duplicates', 'depends_on_id': 'intermediary'}])
        issues.extend([intermediary, canonical])
        path = self.root / 'state/reliability/beads-index.json'
        old_index = path.read_text()
        sync(self.config, bd)
        self.assertNotIn(('canonical', '--status=open'), actions)
        self.assertEqual('canonical', json.loads(path.read_text())[key]['task_id'])
        canonical['metadata'].pop('factory_reliability')
        path.unlink()
        sync(self.config, bd)
        self.assertNotIn(('canonical', '--status=open'), actions)

        path.write_text(old_index)
        self.job['attempt_dir'] = 'new-occurrence'
        observe(self.store, self.job, self.failure)
        sync(self.config, bd)
        self.assertIn(('canonical', '--status=open'), actions)

    def test_one_job_recovery_cannot_mask_another_unresolved_job(self):
        observe(self.store, self.job, self.failure)
        second = {**self.job, 'id': 'second', 'attempt_dir': 'second-attempt'}
        observe(self.store, second, self.failure)
        observe(self.store, second, {'status': 'completed'})
        self.assertIsNone(report(self.config)['incidents'][0]['recovered_at'])
        observe(self.store, self.job, {'status': 'completed'})
        self.assertIsNotNone(report(self.config)['incidents'][0]['recovered_at'])

    def test_invalid_numeric_source_fields_never_escape_to_reports(self):
        observe(self.store, self.job, self.failure)
        for field in ('occurrences', 'first_seen', 'last_seen', 'recovered_at'):
            with self.store.connect() as db:
                db.execute('UPDATE reliability_incidents SET ' + field + '=?', ('synthetic-private',))
            value = report(self.config)
            self.assertEqual([], value['incidents'])
            self.assertEqual(1, value['unavailable_sources'])
            self.assertNotIn('synthetic-private', json.dumps(value))
            with self.store.connect() as db:
                db.execute('UPDATE reliability_incidents SET ' + field + '=1')

    def test_concurrent_project_exports_share_target_tracker_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        import time
        observe(self.store, self.job, self.failure)
        other_config = {**self.config, 'state_dir': str(self.root / 'second-state')}
        other = Store(other_config['state_dir'])
        observe(other, {**self.job, 'id': 'other-job'}, self.failure)
        issues = []
        def bd(config, action, *args, **kwargs):
            if action == 'list':
                snapshot = list(issues)
                time.sleep(0.03)
                return snapshot
            if action == 'create':
                metadata = json.loads(next(a.split('=', 1)[1] for a in args if a.startswith('--metadata=')))
                issue = {'id': 'repair-1', 'metadata': metadata, 'status': 'open'}
                issues.append(issue)
                return issue
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda config: sync(config, bd), [self.config, other_config]))
        self.assertEqual(1, len(issues))

    def test_automatic_repairs_require_separate_factory_and_reserve_unresolved_scope(self):
        app = self.root / 'application'
        factory = self.root / 'factory'
        for repo in (app, factory):
            repo.mkdir()
            for args in (['init', '-b', 'main'], ['config', 'user.name', 'Test'],
                         ['config', 'user.email', 'test@local.invalid']):
                subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
            (repo / 'README.md').write_text('synthetic')
            git(repo, 'add', '.')
            git(repo, 'commit', '-m', 'initial')
        target = {'role': 'factory-repair', 'repo': str(factory), 'state_dir': str(self.root / 'repair-state'),
                  'base_branch': 'main', 'runtime': 'codex', 'task_policy': 'source',
                  'integration_policy': 'disabled', 'max_active_jobs': 1,
                  'reliability_repair_paths': ['factory', 'tests']}
        path = self.root / 'repair-config.json'
        path.write_text(json.dumps(target))
        config = {**self.config, 'repo': str(app), 'reliability_repair_config': str(path),
                  'reliability_factory_repo': str(factory), 'runtime': 'codex',
                  'integration_policy': 'disabled'}
        source_path = self.root / 'source-config.json'
        source_path.write_text(json.dumps(config))
        observe(self.store, self.job, self.failure)
        with patch('factory.cli.status', return_value={'status': 'running', 'ready': True}):
            value = dispatch(config)
            self.assertEqual('repair_dispatched', value['status'])
            self.assertEqual('repair_capacity_reserved', dispatch(config)['status'])
        job = Store(target['state_dir']).jobs()[0]
        self.assertEqual(['factory', 'tests'], job['payload']['allowed_paths'])
        self.assertNotIn('synthetic-private', job['payload']['requirements'])
        self.assertEqual('disabled', json.loads(path.read_text())['integration_policy'])

        repair_store = Store(target['state_dir'])
        repair_store.update(job['id'], stage='ready')
        with self.assertRaisesRegex(ValueError, 'ready_repair_requires_superseding_revision'):
            retire_repair(path, source_path, job['id'])
        with self.assertRaisesRegex(ValueError, 'superseding_revision_not_on_repair_base'):
            retire_repair(path, source_path, job['id'], superseded_by='a' * 40)
        revision = git(factory, 'rev-parse', 'main')
        with self.assertRaisesRegex(ValueError, 'superseding_revision_not_on_repair_base'):
            retire_repair(path, source_path, job['id'], superseded_by=revision)
        git(factory, 'tag', '-a', 'base-alias', '-m', 'Annotated original base', revision)
        annotated_base = git(factory, 'rev-parse', 'base-alias')
        with self.assertRaisesRegex(ValueError, 'superseding_revision_not_on_repair_base'):
            retire_repair(path, source_path, job['id'], superseded_by=annotated_base)
        bad_config = self.root / 'copied-repair-config.json'
        bad_config.write_text(json.dumps({**target, 'repo': str(app), 'state_dir': config['state_dir']}))
        from factory.cli import enqueue
        unrelated = enqueue({**config, 'task_policy': 'source', 'base_branch': 'main'},
                            'application-job', 'Synthetic application change')
        self.store.update(unrelated['id'], stage='failed')
        with self.assertRaisesRegex(ValueError, 'repair_project_binding_missing'):
            retire_repair(bad_config, source_path, unrelated['id'])
        path.write_text(bad_config.read_text())
        with self.assertRaisesRegex(ValueError, 'repair_project_binding_missing'):
            retire_repair(path, source_path, unrelated['id'])
        second_app = self.root / 'second-application'
        second_app.mkdir()
        git(second_app, 'init')
        second_config = self.root / 'second-source-config.json'
        second_config.write_text(json.dumps({**config, 'repo': str(second_app),
                                             'state_dir': str(self.root / 'second-state'),
                                             'reliability_repair_config': str(bad_config),
                                             'reliability_factory_repo': str(app)}))
        with self.assertRaisesRegex(ValueError, 'repair_job_origin_mismatch'):
            retire_repair(bad_config, second_config, unrelated['id'])
        path.write_text(json.dumps(target))
        git(factory, 'commit', '--allow-empty', '-m', 'Synthetic replacement on the repair base')
        revision = git(factory, 'rev-parse', 'main')
        retired = retire_repair(path, source_path, job['id'], superseded_by=revision)
        self.assertEqual('retired', retired['stage'])
        self.assertEqual({'prior_stage': 'ready', 'superseded_by': revision}, retired['outcome']['repair_retirement'])
        self.assertEqual(retired, retire_repair(path, source_path, job['id'], superseded_by=revision))
        with self.assertRaisesRegex(ValueError, 'job_not_resumable'):
            repair_store.resume(job['id'])

        with patch('factory.cli.status', return_value={'status': 'running', 'ready': True}):
            self.assertEqual('no_new_repair_work', dispatch(config)['status'])
            self.job['attempt_dir'] = 'attempt-2'
            observe(self.store, self.job, {**self.failure, 'blocker': 'agent_process_failed'})
            dispatched = dispatch(config)
        self.assertEqual('repair_dispatched', dispatched['status'])
        self.assertNotEqual(job['id'], dispatched['job_id'])
        failed = repair_store.get(dispatched['job_id'])
        legacy_payload = {key: value for key, value in failed['payload'].items() if key != 'origin'}
        failed = repair_store.update(failed['id'], stage='failed', outcome=self.failure, payload=legacy_payload)
        retired = retire_repair(path, source_path, failed['id'])
        self.assertEqual('failed', retired['outcome']['repair_retirement']['prior_stage'])
        self.assertEqual(self.failure['diagnostic'], retired['outcome']['diagnostic'])

        manual = enqueue(target, 'legacy-reviewed-1', 'Synthetic legacy repair')
        manual_tree = Path(manual['worktree'])
        (manual_tree / 'repair.txt').write_text('legacy repair')
        git(manual_tree, 'add', 'repair.txt')
        git(manual_tree, 'commit', '-m', 'Reviewed branch')
        manual_revision = git(manual_tree, 'rev-parse', 'HEAD')
        repair_store.update(manual['id'], stage='ready', tests_passed=True,
                            revision=manual_revision, reviewed_revision=manual_revision, review_result='approved')
        git(factory, 'commit', '--allow-empty', '-m', 'Mention the repair (legacy-reviewed-1)')
        unrelated_revision = git(factory, 'rev-parse', 'main')
        with self.assertRaisesRegex(ValueError, 'repair_job_origin_mismatch'):
            retire_repair(path, source_path, manual['id'], superseded_by=unrelated_revision)
        (factory / 'repair.txt').write_text('ported repair')
        git(factory, 'add', 'repair.txt')
        git(factory, 'commit', '-m', 'Deliver the repair (legacy-reviewed-1)')
        replacement = git(factory, 'rev-parse', 'main')
        git(factory, 'commit', '--allow-empty', '-m', 'Unrelated follow-up')
        follow_up = git(factory, 'rev-parse', 'main')
        with self.assertRaisesRegex(ValueError, 'repair_job_origin_mismatch'):
            retire_repair(path, source_path, manual['id'], superseded_by=follow_up)
        git(factory, 'config', 'core.quotePath', 'false')
        unrelated_name = 'repair.txt\u2028unrelated.txt'
        (factory / unrelated_name).write_text('unrelated')
        git(factory, 'add', '--', unrelated_name)
        git(factory, 'commit', '-m', 'Follow-up mentioning legacy-reviewed-1')
        with self.assertRaisesRegex(ValueError, 'repair_job_origin_mismatch'):
            retire_repair(path, source_path, manual['id'], superseded_by=git(factory, 'rev-parse', 'main'))
        self.assertEqual('retired', retire_repair(path, source_path, manual['id'],
                                                 superseded_by=replacement)['stage'])

        target['repo'] = str(app)
        path.write_text(json.dumps(target))
        with self.assertRaisesRegex(ValueError, 'repair_requires_separate_factory_repository'):
            dispatch(config)

    def test_supervisor_faults_are_observed_without_duplicate_poll_counts(self):
        with Supervisor({'state_dir': self.config['state_dir']}, lambda *_: []) as supervisor:
            supervisor._block(self.job, 'worker_watchdog_timeout')
            supervisor._block(self.job, 'worker_watchdog_timeout')
        values = report(self.config)['incidents']
        self.assertEqual(1, values[0]['occurrences'])
        self.assertEqual('worker_watchdog_timeout', values[0]['blocker'])

    def test_old_or_missing_source_is_reported_as_unavailable(self):
        self.config['reliability_sources'] = [str(self.root / 'missing')]
        self.assertEqual(1, report(self.config)['unavailable_sources'])

    def test_free_text_never_survives_result_sanitization(self):
        result = sanitize_result({**self.failure, 'stderr': 'private',
                                  'diagnostic': {'phase': 'private', 'exit_code': True, 'command_index': 3, 'stderr': 'private'}})
        self.assertEqual({'command_index': 3}, result['diagnostic'])


if __name__ == '__main__':
    unittest.main()
