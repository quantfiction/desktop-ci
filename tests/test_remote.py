"""Controller tests: a disposable Git repo and a fake desktop transport.

No network, SSH, or guest is touched; the fake transport returns the lines a
guest job would print, so these tests cover request identity, result
validation and exit-code mapping, not the guest itself.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from desktop_ci import config as project_config  # noqa: E402
from desktop_ci import protocol  # noqa: E402
from desktop_ci import remote  # noqa: E402
from desktop_ci import source  # noqa: E402
from tests.helpers import load_worker  # noqa: E402

CONFIG_TOML = '''
version = 1
project = "demo"
[toolchain.pins]
node = "24.19.0"
[[setup]]
name = "install"
run = ["pnpm", "install"]
network = true
[checks]
census = "preflight-history"
[[checks.phase]]
name = "lint"
task = "lint"
[[checks.phase]]
name = "typecheck"
task = "typecheck"
[[checks.phase]]
name = "test"
task = "test"
[bisect]
run = ["pnpm", "exec", "turbo", "run", "{task}", "--filter={package}"]
'''


class ControllerFixture(unittest.TestCase):
    """A disposable repo plus a fake desktop transport; the tests live in the subclasses."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-remote-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        source.git(self.repo, 'init', '--quiet', '--template=', '--initial-branch=fixture')
        source.git(self.repo, 'config', 'user.name', 'Remote Test')
        source.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'pnpm-lock.yaml').write_text("lockfileVersion: '9.0'\n")
        (self.repo / 'app.txt').write_text('v1\n')
        (self.repo / '.desktop-ci.toml').write_text(CONFIG_TOML)
        source.git(self.repo, 'add', '--all')
        source.git(self.repo, 'commit', '--quiet', '-m', 'fixture')
        self.sha = source.git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.result_file = self.root / 'result.json'
        os.environ['XDG_STATE_HOME'] = str(self.root / 'state')
        self.addCleanup(os.environ.pop, 'XDG_STATE_HOME', None)
        config = patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.root / 'config')})  # never this machine's own
        config.start()
        self.addCleanup(config.stop)
        self.config = project_config.parse(CONFIG_TOML)
        self.sent = None
        self.original = remote.tailscale
        self.addCleanup(setattr, remote, 'tailscale', self.original)

    def args(self, operation='checks', task=None, **options):
        values = dict(repo=str(self.repo), commit=self.sha, operation=operation, task=task,
                      result=str(self.result_file), config=None, lock=[], project='demo', require=None)
        return argparse.Namespace(**{**values, **options})

    def fake(self, outcome):
        """Install a transport that answers like a guest job, via OUTCOME(request)."""
        def transport(host, command, data, timeout, on_line=None):
            self.sent = json.loads(data)
            status, lines = outcome(self.sent)
            for line in lines:
                if on_line:
                    on_line(line)
            return status, lines
        remote.tailscale = transport

    def result_for(self, request, exit_code=0, steps=None, failed_tasks=(), metrics=None):
        names = project_config.step_names(self.config, request['operation'])
        steps = steps if steps is not None else names
        manifest = request['manifest']
        value = {'schema': 3, 'status': 'complete', 'project': request['project'],
                 'required_sha256': request['required_sha256'],
                 'job_id': request['job_id'], 'nonce': request['nonce'],
                 'commit': manifest['commit'], 'tree': manifest['tree'], 'lock_sha256': manifest['lock_sha256'],
                 'profile_sha256': request['profile_sha256'], 'operation': request['operation'],
                 'runner_id': request['runner_id'], 'exit_code': exit_code, 'duration_ms': 1000,
                 'steps': [{'name': name, 'exit_code': 0, 'duration_ms': 1} for name in steps],
                 'failed_tasks': list(failed_tasks),
                 'metrics': metrics or {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 3,
                                        'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0,
                                        'reports': 1, 'report_counts': {'web.json': 3},
                                        'cache_hits': 0, 'cache_misses': 4, 'failed_tests': []}}
        if exit_code:
            value['steps'][-1]['exit_code'] = exit_code
        return 'CI_DESKTOP_RESULT: ' + json.dumps(value)

    def run_quiet(self, args):
        with contextlib.redirect_stderr(io.StringIO()):
            return remote.run(args)


class ControllerTests(ControllerFixture):
    def test_profile_and_steps_match_the_worker_and_protocol_limits(self):
        files = remote.load_guest_files()
        profile, hashes = remote.profile_for(files, self.config)
        self.assertEqual(profile, load_worker().profile_sha256(hashes, 'demo', {'node': '24.19.0'}))
        for operation in project_config.OPERATIONS:
            names = project_config.step_names(self.config, operation)
            self.assertLessEqual(len(names), 16)
            self.assertTrue(all(protocol.STEP_NAME.fullmatch(name) for name in names))

    def test_green_job_writes_the_validated_result(self):
        self.fake(lambda request: (0, ['CI_DESKTOP_STAGE: source-import', self.result_for(request)]))
        self.assertEqual(self.run_quiet(self.args()), remote.EXIT_GREEN)
        result = json.loads(self.result_file.read_text())
        self.assertEqual((result['commit'], result['exit_code']), (self.sha, 0))
        # The exact commit, its own worker code, and nothing from the working tree.
        self.assertEqual(self.sent['manifest']['commit'], self.sha)
        self.assertEqual(set(self.sent['_files']),
                         {'worker.py', 'network.py', 'network_proof.py', 'receiver.py', 'ci_config.py',
                          'census.py', 'userfs.py', 'ipcclean.py', 'cache_server.py', 'cache_promote.py'})
        self.assertEqual(project_config.validate(self.sent['config']), self.config)  # the commit's own config
        self.assertEqual((self.sent['project'], self.sent['required'], self.sent['required_sha256']),
                         ('demo', None, None))

    def test_a_config_that_asks_for_unit_limits_sends_them_and_only_a_receipt_naming_them_counts(self):
        self.fake(lambda request: (0, [self.result_for(request)]))
        self.assertEqual(self.run_quiet(self.args()), remote.EXIT_GREEN)
        self.assertNotIn('unit', self.sent)
        asked = self.root / 'asked.toml'
        asked.write_text(CONFIG_TOML + '[limits]\ncpu_percent = 800\nmemory_gb = 15\n')
        unit = {'cpu_percent': 800, 'memory_gb': 15}
        metrics = json.loads(self.result_for(self.sent).split(': ', 1)[1])['metrics']
        self.fake(lambda request: (0, [self.result_for(request, metrics={**metrics, 'unit': unit})]))
        self.assertEqual(self.run_quiet(self.args(config=str(asked))), remote.EXIT_GREEN)
        self.assertEqual(self.sent['unit'], unit)
        self.assertEqual(json.loads(self.result_file.read_text())['metrics']['unit'], unit)
        for name, echoed in (('none', None), ('the default', {'cpu_percent': 400}), ('another', {'cpu_percent': 700})):
            with self.subTest(echoed=name):
                self.result_file.unlink(missing_ok=True)
                extra = {} if echoed is None else {'unit': echoed}
                self.fake(lambda request: (0, [self.result_for(request, metrics={**metrics, **extra})]))
                self.assertEqual(self.run_quiet(self.args(config=str(asked))), remote.EXIT_UNAVAILABLE)
                self.assertFalse(self.result_file.exists())
        self.fake(lambda request: (0, [self.result_for(request, metrics={**metrics, 'unit': unit})]))
        self.assertEqual(self.run_quiet(self.args()), remote.EXIT_UNAVAILABLE)

    def test_red_job_is_red_with_its_failed_tasks(self):
        def red(request):
            names = project_config.step_names(self.config, 'checks')[:7]
            metrics = {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 2, 'tests_failed': 1,
                       'tests_pending': 0, 'critical_skipped': 0, 'reports': 1, 'report_counts': {'web.json': 2},
                       'cache_hits': None, 'cache_misses': None,
                       'failed_tests': ['@x/app#test :: a.test.ts :: works']}
            return 0, [self.result_for(request, 1, names, ['@x/app#test'], metrics)]
        self.fake(red)
        self.assertEqual(self.run_quiet(self.args()), remote.EXIT_RED)
        self.assertEqual(json.loads(self.result_file.read_text())['failed_tasks'], ['@x/app#test'])

    def test_unavailable_stale_or_missing_results_never_count(self):
        cases = {
            'transport failure': lambda request: (255, [self.result_for(request)]),
            'no result': lambda request: (0, ['CI_DESKTOP_ERROR: AssertionError']),
            'two results': lambda request: (0, [self.result_for(request)] * 2),
            'stale nonce': lambda request: (0, [self.result_for({**request, 'nonce': 'f' * 64})]),
            'other commit': lambda request: (0, [self.result_for(
                {**request, 'manifest': {**request['manifest'], 'commit': 'f' * 40}})]),
            'green without census': lambda request: (0, [self.result_for(request, metrics={
                'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 0, 'tests_failed': 0,
                'tests_pending': 0, 'critical_skipped': 0, 'reports': 0, 'report_counts': {},
                'cache_hits': None, 'cache_misses': None, 'failed_tests': []})]),
        }
        for name, outcome in cases.items():
            with self.subTest(case=name):
                self.result_file.unlink(missing_ok=True)
                self.fake(outcome)
                self.assertEqual(self.run_quiet(self.args()), remote.EXIT_UNAVAILABLE)
                self.assertFalse(self.result_file.exists())

    def test_bisect_sends_one_task_and_needs_no_suite_census(self):
        none = {name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS}
        self.fake(lambda request: (0, [self.result_for(request, metrics={**none, 'report_counts': None, 'failed_tests': []})]))
        self.assertEqual(self.run_quiet(self.args('bisect', '@x/app#test')), remote.EXIT_GREEN)
        self.assertEqual((self.sent['operation'], self.sent['task']), ('bisect', '@x/app#test'))

    def test_bisect_infrastructure_failures_are_indeterminate(self):
        names = project_config.step_names(self.config, 'bisect')
        for step, code in [('install', 1), ('toolchain-verify', 1),
                           ('task-run', 124), ('task-run', 137), ('task-run', 143),
                           ('source-identity', 1)]:
            with self.subTest(step=step, code=code):
                self.result_file.unlink(missing_ok=True)
                prefix = names[:names.index(step) + 1]
                self.fake(lambda request: (0, [self.result_for(request, code, prefix)]))
                self.assertEqual(self.run_quiet(self.args('bisect', '@x/app#test')), remote.EXIT_UNAVAILABLE)
                self.assertFalse(self.result_file.exists())

    def test_bisect_completed_task_failure_remains_red(self):
        names = project_config.step_names(self.config, 'bisect')
        prefix = names[:names.index('task-run') + 1]
        self.fake(lambda request: (0, [self.result_for(request, 1, prefix)]))
        self.assertEqual(self.run_quiet(self.args('bisect', '@x/app#test')), remote.EXIT_RED)
        self.assertEqual(json.loads(self.result_file.read_text())['exit_code'], 1)

    def test_bad_arguments_are_usage_errors_not_red(self):
        for args in (self.args('bisect', None), self.args('bisect', '$(x)#test'), self.args('checks', '@x/app#test'),
                     argparse.Namespace(**{**vars(self.args()), 'commit': 'not-a-rev'})):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    remote.run(args)
                self.assertEqual(raised.exception.code, remote.EXIT_USAGE)


class BindingAndRequiredTests(ControllerFixture):
    """The caller, not the commit, decides which project a job is and what green must prove."""

    PROFILE = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
               'min_tests_passed': 3, 'critical_suite_pattern': None, 'required_reports': {'web.json': 1}}

    def setUp(self):
        super().setUp()
        saved = os.environ.get('XDG_CONFIG_HOME')
        self.addCleanup(lambda: os.environ.pop('XDG_CONFIG_HOME', None) if saved is None
                        else os.environ.__setitem__('XDG_CONFIG_HOME', saved))
        os.environ['XDG_CONFIG_HOME'] = str(self.root / 'config')

    def registry(self, text):
        path = self.root / 'config' / 'desktop-ci' / 'config.toml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def profile_file(self, profile=None):
        path = self.root / 'required.json'
        path.write_text(json.dumps(self.PROFILE if profile is None else profile))
        return str(path)

    def refused(self, args, pattern=None):
        remote.tailscale = lambda *a, **k: self.fail('contacted the desktop')
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            remote.run(args)
        self.assertEqual(raised.exception.code, remote.EXIT_USAGE)
        if pattern:
            self.assertRegex(err.getvalue(), pattern)

    def test_a_commit_cannot_name_another_project_to_borrow_its_policy_fixtures_and_cache(self):
        self.refused(self.args(project='mindhive'), r'says it is project demo, but this repo is bound to mindhive')

    def test_a_config_with_a_network_step_after_an_offline_step_is_refused_before_anything_is_sent(self):
        bad = CONFIG_TOML.replace('[[setup]]', '[[setup]]\nname = "offline-first"\nrun = ["true"]\n\n[[setup]]', 1)
        bad += '\n[[setup]]\nname = "late-install"\nrun = ["pnpm", "add", "x"]\nnetwork = true\n'
        (self.repo / '.desktop-ci.toml').write_text(bad)
        source.git(self.repo, 'commit', '--quiet', '-am', 'reorder')
        sha = source.git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.refused(self.args(commit=sha), r'network step')

    def test_the_registry_binds_a_repo_by_checkout_path_or_remote(self):
        self.registry(f'[projects.demo]\npaths = ["{self.repo}"]\n')
        self.fake(lambda request: (0, [self.result_for(request)]))
        self.assertEqual(self.run_quiet(self.args(project=None)), remote.EXIT_GREEN)
        self.assertEqual(self.sent['project'], 'demo')
        source.git(self.repo, 'remote', 'add', 'origin', 'git@github.com:Example/Demo.git')
        self.registry('[projects.demo]\nremotes = ["https://github.com/example/demo"]\n')
        self.assertEqual(self.run_quiet(self.args(project=None)), remote.EXIT_GREEN)

    def test_a_worktree_is_bound_like_its_main_checkout(self):
        self.registry(f'[projects.demo]\npaths = ["{self.repo}"]\n')
        worktree = self.root / 'wt'
        source.git(self.repo, 'worktree', 'add', '--quiet', '-b', 'side', str(worktree))
        self.assertEqual(remote.bound_project(worktree, None), 'demo')

    def test_the_flag_cannot_contradict_the_registry_and_an_unknown_repo_needs_a_flag(self):
        self.registry(f'[projects.other]\npaths = ["{self.repo}"]\n')
        self.refused(self.args(project='demo'), r'registered as other, not demo')
        self.registry('[projects.other]\npaths = ["/somewhere/else"]\n')
        self.refused(self.args(project=None), r'no single project is registered')
        self.registry(f'[projects.a]\npaths = ["{self.repo}"]\n[projects.b]\npaths = ["{self.repo}"]\n')
        self.refused(self.args(project=None), r'matches several projects')
        self.refused(self.args(project='Bad Name'), r'not a valid project name')

    def test_a_required_profile_travels_with_the_request_and_its_hash_comes_back(self):
        path = self.profile_file()
        self.fake(lambda request: (0, [self.result_for(request)]))
        self.assertEqual(self.run_quiet(self.args(require=path)), remote.EXIT_GREEN)
        self.assertEqual(project_config.validate_required(self.sent['required']), self.sent['required'])
        self.assertEqual(self.sent['required_sha256'], __import__('hashlib').sha256(Path(path).read_bytes()).hexdigest())
        self.assertEqual(json.loads(self.result_file.read_text())['required_sha256'], self.sent['required_sha256'])

    def test_a_receipt_that_lacks_the_required_evidence_never_counts(self):
        cases = {'a required report is absent': self.profile_file({**self.PROFILE, 'required_reports': {'db.json': 0}}),
                 'too few tests': self.profile_file({**self.PROFILE, 'min_tests_passed': 4})}
        for label, path in cases.items():
            with self.subTest(case=label):
                self.result_file.unlink(missing_ok=True)
                self.fake(lambda request: (0, [self.result_for(request)]))
                self.assertEqual(self.run_quiet(self.args(require=path)), remote.EXIT_UNAVAILABLE)
                self.assertFalse(self.result_file.exists())

    def test_a_receipt_that_echoes_another_profile_never_counts(self):
        def wrong(request):
            return 0, [self.result_for({**request, 'required_sha256': '0' * 64})]
        self.fake(wrong)
        self.assertEqual(self.run_quiet(self.args(require=self.profile_file())), remote.EXIT_UNAVAILABLE)

    def test_a_commit_that_turns_the_census_off_is_still_held_to_the_profile(self):
        relaxed = self.root / 'relaxed.toml'
        relaxed.write_text(CONFIG_TOML.replace('census = "preflight-history"', 'census = "none"'))
        none = {name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS}
        self.fake(lambda request: (0, [self.result_for(request, metrics={**none, 'report_counts': None,
                                                                          'failed_tests': []})]))
        self.assertEqual(self.run_quiet(self.args(config=str(relaxed))), remote.EXIT_GREEN)  # nothing required of it
        self.result_file.unlink()
        self.assertEqual(self.run_quiet(self.args(config=str(relaxed), require=self.profile_file())),
                         remote.EXIT_UNAVAILABLE)

    def test_phases_the_profile_does_not_know_are_refused_before_anything_is_sent(self):
        self.refused(self.args(require=self.profile_file({**self.PROFILE, 'phases': ['lint', 'test']})),
                     r'phases differ from the required profile')

    def test_an_invalid_or_unreadable_profile_is_a_usage_error(self):
        broken = self.root / 'broken.json'
        broken.write_text('{"version": 1, "version": 1}')
        for path in (broken, self.root / 'missing.json', self.profile_file({**self.PROFILE, 'extra': 1}),
                     self.profile_file({**self.PROFILE, 'min_tests_passed': 0}),
                     self.profile_file({**self.PROFILE, 'required_reports': {'../x.json': 1}})):
            with self.subTest(path=Path(path).name):
                self.refused(self.args(require=str(path)), r'required profile')

    def test_a_bisect_needs_no_profile_and_is_not_held_to_one(self):
        none = {name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS}
        self.fake(lambda request: (0, [self.result_for(request, metrics={**none, 'report_counts': None,
                                                                          'failed_tests': []})]))
        self.assertEqual(self.run_quiet(self.args('bisect', '@x/app#test', require=self.profile_file())),
                         remote.EXIT_GREEN)
        self.assertEqual((self.sent['required'], self.sent['required_sha256']), (None, None))


class LogsTests(unittest.TestCase):
    """The guest's log reader, run for real against a fake job directory."""
    JOB = 'a' * 32

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-logs-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / self.JOB).mkdir()
        (self.root / self.JOB / 'request.json').write_text(json.dumps({'project': 'demo'}))
        self.tmp = self.root / 'projects' / 'demo' / 'tmp'
        (self.root / 'test.env').write_text('DATABASE_URL=postgresql://u:s3cretpw@localhost:5450/x\n')
        self.log = self.root / self.JOB / 'application-checks.log'

    def read(self, *options, step='application-checks'):
        """Run the guest reader with /tmp/preflight-runs moved to <root>/runs."""
        code = (remote.LOGS.replace('/var/lib/mindhive-ci-validation', str(self.root))
                .replace('/var/lib/desktop-ci/projects', str(self.root / 'projects'))
                .replace('/home/ci/.config/mindhive-ci/test.env', str(self.root / 'test.env'))
                .replace('/etc/desktop-ci/fixtures/*.env', str(self.root / 'none-*')))
        argv = [self.JOB, step, '120', '', ''] if not options else [self.JOB, step, *options]
        done = subprocess.run([sys.executable, '-B', '-c', code, *argv], capture_output=True, text=True,
                              timeout=20, check=False)
        if done.returncode:
            raise AssertionError(done.stderr)
        return done.stdout.splitlines()

    def test_default_is_the_last_120_lines(self):
        self.log.write_text(''.join(f'line {n}\n' for n in range(500)))
        lines = self.read()
        self.assertEqual((len(lines), lines[0], lines[-1]), (120, 'line 380', 'line 499'))

    def test_lines_option_returns_more_up_to_the_cap(self):
        self.log.write_text(''.join(f'line {n}\n' for n in range(3000)))
        self.assertEqual(len(self.read('1500', '', '')), 1500)
        done = subprocess.run([sys.executable, '-c', remote.LOGS, self.JOB, 'application-checks', '2001', '', ''],
                              capture_output=True, timeout=20, check=False)
        self.assertNotEqual(done.returncode, 0)

    def test_task_keeps_only_that_turbo_tasks_lines_and_match_narrows_them(self):
        self.log.write_text('\n'.join([
            '@second-brain/db-client:test:db:  FAIL  a.test.ts > flaky',
            '@second-brain/web:test: ok',
            '@second-brain/db-client:test:db: AssertionError: expected 1 to be 2',
            '@second-brain/db-client:test: unrelated',
            '//:test:scripts: root line', '']))
        self.assertEqual(self.read('120', '@second-brain/db-client#test:db', ''), [
            '@second-brain/db-client:test:db:  FAIL  a.test.ts > flaky',
            '@second-brain/db-client:test:db: AssertionError: expected 1 to be 2'])
        self.assertEqual(self.read('120', '@second-brain/db-client#test:db', 'Assertion'),
                         ['@second-brain/db-client:test:db: AssertionError: expected 1 to be 2'])
        self.assertEqual(self.read('120', '//#test:scripts', ''), ['//:test:scripts: root line'])
        self.assertEqual(self.read('120', '', 'ok$'), ['@second-brain/web:test: ok'])

    def test_task_search_reaches_past_the_default_tail_but_stays_scrubbed(self):
        early = '@x/db:test:db: FAIL early.test.ts url=postgresql://u:s3cretpw@localhost/x token=abc123'
        self.log.write_text(early + '\n' + ''.join(f'@x/web:test: noise {n}\n' for n in range(60000)))
        self.assertGreater(self.log.stat().st_size, 262144)
        self.assertEqual(self.read()[0].startswith('@x/web:test: noise'), True)
        (found,) = self.read('120', '@x/db#test:db', '')
        self.assertIn('FAIL early.test.ts', found)
        self.assertNotIn('s3cretpw', found)
        self.assertNotIn('abc123', found)

    def test_preflight_step_reads_the_phase_log_the_checks_log_points_to(self):
        runs = self.tmp / 'preflight-runs' / '20261106T163135Z-482947'
        runs.mkdir(parents=True)
        (runs / 'test.log').write_text('@x/db:test:db:  FAIL  flaky.test.ts > a\n@x/web:test: ok\n')
        # The job saw its own /tmp; the guest maps it to the project's private directory.
        self.log.write_text('Logs:\n  Test:      /tmp/preflight-runs/20261106T163135Z-482947/test.log\n')
        self.assertEqual(self.read('120', '@x/db#test:db', '', step='preflight-test'),
                         ['@x/db:test:db:  FAIL  flaky.test.ts > a'])
        with self.assertRaises(AssertionError):
            self.read('120', '', '', step='preflight-lint')  # no lint log was named

    def test_preflight_step_refuses_a_log_reached_through_a_symlink(self):
        real = self.root / 'elsewhere'
        real.mkdir()
        (real / 'test.log').write_text('secret\n')
        (self.tmp / 'preflight-runs').mkdir(parents=True)
        (self.tmp / 'preflight-runs' / '20261106T163135Z-482947').symlink_to(real)
        self.log.write_text('Test: /tmp/preflight-runs/20261106T163135Z-482947/test.log\n')
        with self.assertRaises(AssertionError):
            self.read('120', '', '', step='preflight-test')

    def test_preflight_step_needs_the_jobs_project_and_stays_inside_its_private_tmp(self):
        runs = self.tmp / 'preflight-runs' / '20261106T163135Z-482947'
        runs.mkdir(parents=True)
        (runs / 'test.log').write_text('line\n')
        self.log.write_text('Test: /tmp/preflight-runs/20261106T163135Z-482947/test.log\n')
        (self.root / self.JOB / 'request.json').write_text(json.dumps({'project': '../elsewhere'}))
        with self.assertRaises(AssertionError):
            self.read('120', '', '', step='preflight-test')
        (self.root / self.JOB / 'request.json').write_text('{}')  # an old job without a project
        with self.assertRaises(AssertionError):
            self.read('120', '', '', step='preflight-test')

    def test_controller_validates_and_forwards_the_options(self):
        sent = []
        original = (remote.tailscale, remote.broker)
        self.addCleanup(lambda: setattr(remote, 'tailscale', original[0]) or setattr(remote, 'broker', original[1]))
        remote.broker = lambda conf, command, timeout: command
        remote.tailscale = lambda host, command, data, timeout, on_line=None: (sent.append(command), (0, ['x']))[1]
        base = dict(job=self.JOB, step='application-checks', lines=300, task='@x/db#test:db', match='FAIL|Error')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(remote.logs(argparse.Namespace(**base)), 0)
        self.assertTrue(sent[0].endswith(f" {self.JOB} application-checks 300 '@x/db#test:db' 'FAIL|Error'"), sent[0])
        for bad in ({'lines': 0}, {'lines': 2001}, {'task': '$(x)#t'}, {'match': '('}, {'match': 'é'},
                    {'match': 'a' * 201}):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                remote.logs(argparse.Namespace(**{**base, **bad}))
            self.assertEqual(raised.exception.code, remote.EXIT_USAGE)
        self.assertEqual(len(sent), 1)


class ControllerContractTests(unittest.TestCase):
    """What the controller sends and what it refuses, beyond a single job's result."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-contract-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        source.git(self.repo, 'init', '--quiet', '--template=', '--initial-branch=fixture')
        source.git(self.repo, 'config', 'user.name', 'Contract Test')
        source.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'pnpm-lock.yaml').write_text("lockfileVersion: '9.0'\n")
        source.git(self.repo, 'add', '--all')
        source.git(self.repo, 'commit', '--quiet', '-m', 'no config yet')
        self.sha = source.git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        os.environ['XDG_STATE_HOME'] = str(self.root / 'state')
        self.addCleanup(os.environ.pop, 'XDG_STATE_HOME', None)
        self.original = remote.tailscale
        self.addCleanup(setattr, remote, 'tailscale', self.original)

    def args(self, **options):
        values = dict(repo=str(self.repo), commit=self.sha, operation='checks', task=None,
                      result=str(self.root / 'result.json'), config=None, lock=[], project='demo', require=None)
        return argparse.Namespace(**{**values, **options})

    def test_a_commit_without_a_config_is_a_usage_error_and_sends_nothing(self):
        remote.tailscale = lambda *a, **k: self.fail('contacted the desktop')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            remote.run(self.args())
        self.assertEqual(raised.exception.code, remote.EXIT_USAGE)

    def test_config_override_and_an_invalid_config_are_both_checked_before_any_transport(self):
        remote.tailscale = lambda *a, **k: self.fail('contacted the desktop')
        bad = self.root / 'bad.toml'
        bad.write_text('version = 1\nproject = "x"\n[checks]\n')
        for path in (bad, self.root / 'missing.toml'):
            with self.subTest(path=path.name), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                remote.run(self.args(config=str(path)))
            self.assertEqual(raised.exception.code, remote.EXIT_USAGE)

    def test_locks_are_machine_wide_then_the_callers_in_a_fixed_order(self):
        paths = remote.lock_paths([str(self.root / 'b.lock'), str(self.root / 'a.lock')])
        self.assertEqual(paths[0], self.root / 'state' / 'desktop-ci' / 'desktop.lock')
        self.assertEqual([p.name for p in paths[1:]], ['a.lock', 'b.lock'])

    def test_settings_validate_the_desktop_coordinates(self):
        saved = os.environ['DESKTOP_CI_HOST']
        os.environ['DESKTOP_CI_HOST'] = 'not a host'
        self.addCleanup(os.environ.__setitem__, 'DESKTOP_CI_HOST', saved)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.settings()


if __name__ == '__main__':
    unittest.main()
