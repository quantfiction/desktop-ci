"""The census reads a job's test evidence strictly and fails closed on anything incomplete."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import ROOT, as_current_user, load_module, load_worker

census = load_module('census_under_test', ROOT / 'desktop_ci' / 'guest' / 'census.py')
COMMIT = 'c' * 40
PROFILE = {'required_reports': {'web#test.json': 1, 'db#test.json': 0},
           'critical_suite_pattern': r'(^|[-_.])(auth|migration)([-_.]|$)'}


def assertions(passed=0, failed=0, pending=0, todo=0):
    """What Vitest's JSON reporter lists: one record per test, `skipped` counted as pending."""
    statuses = ['passed'] * passed + ['failed'] * failed + ['skipped'] * pending + ['todo'] * todo
    return [{'status': status, 'title': f't{n}', 'fullName': f's t{n}', 'failureMessages': []}
            for n, status in enumerate(statuses)]


def report(passed=3, failed=0, pending=0, todo=0, success=True, suites=None, **overrides):
    if suites is None:
        suites = [{'name': '/r/a.test.ts', 'status': 'failed' if failed else 'passed', 'message': '',
                   'assertionResults': assertions(passed, failed, pending, todo)}]
    value = {'numTotalTests': passed + failed + pending + todo, 'numPassedTests': passed,
             'numFailedTests': failed, 'numPendingTests': pending, 'numTodoTests': todo,
             'numFailedTestSuites': sum(type(s) is dict and s.get('status') == 'failed' for s in suites), 'success': success,
             'testResults': suites}
    value.update(overrides)
    return value


def history_row(phase, mode='fail_fast', log_dir=None, **extra):
    return {'only': phase, 'mode': mode, 'sha': COMMIT[:8], 'build_s': None, phase + '_s': 7,
            'failed_tasks': [], 'failed_tests': [], 'log_dir': log_dir, **extra}


class CensusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-census-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs = self.root / 'runs'
        self.log_dir = self.runs / '20261107T000000Z-1'
        self.reports = self.log_dir / 'vitest'
        self.reports.mkdir(parents=True)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.put('web#test.json', report(5))
        self.put('db#test.json', report(0))
        self.write_history()

    def put(self, name, value):
        (self.reports / name).write_text(value if isinstance(value, str) else json.dumps(value))

    def write_history(self, rows=None, operation_mode='fail_fast'):
        rows = rows if rows is not None else [history_row('lint', operation_mode), history_row('typecheck', operation_mode),
                                              history_row('test', operation_mode, str(self.log_dir))]
        (self.repo / '.preflight-history.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def collect(self, green=True, operation='checks', profile=PROFILE):
        return census.collect(str(self.repo), COMMIT, operation, green, profile, runs_root=str(self.runs))

    def refuses(self, pattern, **options):
        with self.assertRaisesRegex(census.CensusError, pattern):
            self.collect(**options)

    def test_a_complete_green_census_carries_counts_and_the_report_manifest(self):
        metrics, failed = self.collect()
        self.assertEqual((metrics['tests_passed'], metrics['reports'], metrics['critical_skipped']), (5, 2, 0))
        self.assertEqual(metrics['report_counts'], {'db#test.json': 0, 'web#test.json': 5})
        self.assertEqual((metrics['lint_s'], metrics['test_s'], failed), (7, 7, []))

    def test_a_missing_required_report_fails_a_green_job(self):
        (self.reports / 'web#test.json').unlink()
        self.refuses('required test report is missing')

    def test_a_required_report_that_ran_too_few_tests_fails(self):
        self.put('web#test.json', report(0))
        self.refuses('ran too few tests')

    def test_an_empty_report_set_fails(self):
        for path in self.reports.iterdir():
            path.unlink()
        self.refuses('required test report is missing')
        self.refuses('no test reports', profile={'required_reports': {}, 'critical_suite_pattern': None})

    def test_a_symlinked_report_is_an_error_not_a_skip(self):
        real = self.root / 'real.json'
        real.write_text(json.dumps(report(9)))
        (self.reports / 'web#test.json').unlink()
        (self.reports / 'web#test.json').symlink_to(real)
        self.refuses('cannot open')

    def test_a_symlinked_report_directory_is_an_error(self):
        moved = self.root / 'moved'
        self.reports.rename(moved)
        self.reports.symlink_to(moved, target_is_directory=True)
        self.refuses('cannot open')

    def test_an_oversized_report_is_an_error_not_a_skip(self):
        with patch.object(census, 'MAX_REPORT_BYTES', 100):
            self.refuses('larger than')

    def test_more_than_the_report_cap_is_an_error_not_a_truncation(self):
        for n in range(census.MAX_REPORTS):
            self.put(f'extra{n}.json', report(1))
        self.refuses('more than 64 reports')

    def test_malformed_or_inconsistent_reports_are_errors(self):
        cases = {'not json': '{', 'a list': '[]',
                 'a missing counter': {k: v for k, v in report(5).items() if k != 'numFailedTests'},
                 'a negative counter': report(5, numPassedTests=-1, numTotalTests=-1),
                 'a boolean counter': report(5, numPassedTests=True),
                 'a total that does not match the records': report(5, numTotalTests=99),
                 'no success flag': {k: v for k, v in report(5).items() if k != 'success'},
                 'no suites': {k: v for k, v in report(5).items() if k != 'testResults'},
                 'a malformed suite': report(5, suites=['x'])}
        for label, value in cases.items():
            with self.subTest(case=label):
                self.put('web#test.json', value)
                with self.assertRaises(census.CensusError):
                    self.collect()

    def test_a_report_that_is_not_green_fails_a_green_job(self):
        self.put('db#test.json', report(0, success=False))
        self.refuses('not green')
        self.put('db#test.json', report(2, failed=1))
        self.refuses('not green')

    def test_skipped_critical_suites_are_counted(self):
        suite = {'name': '/r/auth.test.ts', 'status': 'passed', 'assertionResults': assertions(passed=1, pending=1)}
        self.put('web#test.json', report(1, pending=1, suites=[suite]))
        metrics, _ = self.collect()
        self.assertEqual(metrics['critical_skipped'], 1)

    def critical_skipped(self, pattern, *names):
        """critical_skipped when each suite NAME (absolute, or relative to the repo) holds one skipped test."""
        suites = [{'name': name if name.startswith('/') else f'{self.repo}/{name}', 'status': 'passed',
                   'assertionResults': assertions(passed=1, pending=1)} for name in names]
        self.put('web#test.json', report(len(names), pending=len(names), suites=suites))
        profile = {**PROFILE, 'critical_suite_pattern': pattern}
        return self.collect(profile=profile)[0]['critical_skipped']

    def test_critical_directories_match_on_the_repo_relative_path(self):
        directory = r'(^|/)(test/reconstruct|ledger)/'
        for name in ('test/reconstruct/a.test.ts', 'packages/db/test/reconstruct/deep/a.test.ts',
                     'ledger/a.test.ts', 'packages/gateway/ledger/entries.test.ts'):
            with self.subTest(name=name):
                self.assertEqual(self.critical_skipped(directory, name), 1)

    def test_critical_directory_patterns_do_not_match_lookalikes(self):
        directory = r'(^|/)(test/reconstruct|ledger)/'
        for name in ('test/reconstructed/a.test.ts', 'src/ledger-utils/a.test.ts', 'src/myledger/a.test.ts',
                     'src/a.test.ts', 'ledger.test.ts', 'test/other/reconstruct.test.ts'):
            with self.subTest(name=name):
                self.assertEqual(self.critical_skipped(directory, name), 0)

    def test_the_repo_prefix_is_not_part_of_the_matched_path(self):
        """A checkout under a directory named like a critical one must not make every suite critical."""
        suite = f'{self.repo}/ledger/x.test.ts'
        self.assertEqual(self.critical_skipped(r'^ledger/', suite), 1)
        self.assertEqual(self.critical_skipped(r'^repo/', suite), 0)
        self.assertEqual(self.critical_skipped(r'(^|/)repo/', 'src/a.test.ts'), 0)

    def test_basename_patterns_keep_matching_at_any_depth(self):
        for name in ('auth.test.ts', 'src/auth.test.ts', 'packages/x/test/migration-2.test.ts', 'a/b/c/auth.spec.ts'):
            with self.subTest(name=name):
                self.assertEqual(self.critical_skipped(PROFILE['critical_suite_pattern'], name), 1)
        for name in ('author.test.ts', 'src/oauth.test.ts', 'src/a.test.ts', 'auth/a.test.ts'):
            with self.subTest(name=name):
                self.assertEqual(self.critical_skipped(PROFILE['critical_suite_pattern'], name), 0)

    def test_suite_paths_are_normalized_and_nothing_is_silently_exempt(self):
        repo = '/work/repo'
        cases = {'/work/repo/ledger/a.ts': 'ledger/a.ts', '/work/repo/./ledger//a.ts': 'ledger/a.ts',
                 '/work/repo/x/../ledger/a.ts': 'ledger/a.ts', 'ledger/a.ts': 'ledger/a.ts',
                 './ledger/a.ts': 'ledger/a.ts', '/work/repo-other/ledger/a.ts': 'work/repo-other/ledger/a.ts',
                 '/elsewhere/ledger/a.ts': 'elsewhere/ledger/a.ts', '/work/repo/ledger\\a.ts': 'ledger/a.ts', '': ''}
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(census.suite_path(name, repo), expected)
        self.assertTrue(census.is_critical(re.compile(r'^ledger/'), '/work/repo/ledger/a.ts', repo))
        self.assertTrue(census.is_critical(re.compile(r'(^|/)ledger/'), '/elsewhere/ledger/a.ts', repo))

    def test_extra_leading_slashes_name_the_same_file(self):
        # POSIX normpath keeps two leading slashes, yet Linux resolves '//x', '///x' and '/x' alike.
        anchored = re.compile(r'^ledger/')
        for repo in ('/work/repo', '//work/repo', '///work/repo', '/work/repo/'):
            for prefix in ('/', '//', '///', '////'):
                name = prefix + 'work/repo/ledger/a.ts'
                with self.subTest(repo=repo, name=name):
                    self.assertEqual(census.suite_path(name, repo), 'ledger/a.ts')
                    self.assertTrue(census.is_critical(anchored, name, repo))
        for prefix in ('/', '//', '///'):
            name = prefix + 'elsewhere/ledger/a.ts'
            with self.subTest(outside=name):
                self.assertEqual(census.suite_path(name, '/work/repo'), 'elsewhere/ledger/a.ts')
                self.assertTrue(census.is_critical(re.compile(r'(^|/)ledger/'), name, '/work/repo'))
                self.assertFalse(census.is_critical(anchored, name, '/work/repo'))
        # A sibling directory that merely shares the root's text is still outside it.
        self.assertFalse(census.is_critical(anchored, '//work/repo-other/ledger/a.ts', '/work/repo'))

    def test_the_raw_basename_still_matches_so_matching_only_ever_adds(self):
        # A backslash is a legal Linux filename character: the raw basename of this suite is
        # 'auth.test.ts\\ordinary.test.ts', which the pre-path matcher selected. Normalizing '\\' to '/'
        # must not unselect it.
        profiles = {'mindhive': json.loads((ROOT / 'tests' / 'fixtures' / 'mindhive-required.json').read_text())
                    ['critical_suite_pattern']}
        argus = Path.home() / '.config' / 'desktop-ci' / 'argus.desktop-required.json'
        if argus.is_file():
            profiles['argus'] = json.loads(argus.read_text())['critical_suite_pattern']
        cases = {'mindhive': '/work/repo/src/auth.test.ts\\ordinary.test.ts',
                 'argus': '/work/repo/src/reconstruction.test.ts\\ordinary.test.ts'}
        self.assertIn('mindhive', profiles)
        for label, pattern in profiles.items():
            critical = re.compile(pattern)
            name = cases[label]
            with self.subTest(profile=label):
                self.assertTrue(critical.search(os.path.basename(name)), 'the old matcher selected it')
                self.assertTrue(census.is_critical(critical, name, '/work/repo'))
                self.assertEqual(self.critical_skipped(pattern, name), 1)
        # And in general: whatever the old basename matcher selected, the new one selects.
        critical = re.compile(profiles['mindhive'])
        for name in ('/work/repo/a/auth.ts', 'migration.ts', '/x/y\\auth-z', '//work//repo//auth.test.ts', ''):
            with self.subTest(name=name):
                if critical.search(os.path.basename(name)):
                    self.assertTrue(census.is_critical(critical, name, '/work/repo'))

    def test_a_backslash_never_hides_a_critical_directory(self):
        # On Linux '\\..' is an ordinary directory name, so this file really is inside ledger/. Reading the
        # backslash as '/' makes a synthetic '..' that normalizes the ledger/ away; the raw reading must
        # still be consulted.
        repo = '/work/repo'
        ledger = re.compile(r'(^|/)ledger/')
        anchored = re.compile(r'^ledger/')
        for name in ('/work/repo/ledger/\\../ordinary.test.ts', '//work/repo/ledger/\\../ordinary.test.ts',
                     '/work/repo/ledger/a\\..\\b/ordinary.test.ts', '/work/repo/src/ledger/\\../x.ts'):
            with self.subTest(name=name):
                self.assertTrue(census.is_critical(ledger, name, repo))
        self.assertTrue(census.is_critical(anchored, '/work/repo/ledger/\\../ordinary.test.ts', repo))
        self.assertEqual(self.critical_skipped(ledger.pattern, 'ledger/\\../ordinary.test.ts'), 1)
        # The raw POSIX reading is always the first form, so the converted one is never the only one consulted.
        raw_forms = {'/work/repo/ledger/\\\\../a.ts': 'ledger/\\\\../a.ts', '/work/repo/ledger\\\\a.ts': 'ledger\\\\a.ts',
                     '/work/repo/plain.ts': 'plain.ts', '': ''}
        for name, raw in raw_forms.items():
            with self.subTest(forms=name):
                self.assertEqual(census.suite_paths(name, repo)[0], raw)
        # Conversion can only add: whatever the raw form selects, is_critical selects, for any pattern.
        for pattern in (r'(^|/)ledger/', r'^ledger/', r'(^|[-_.])(auth|migration)([-_.]|$)', r'\\\.\\.'):
            critical = re.compile(pattern)
            for name in ('/work/repo/ledger/\\../o.ts', '/work/repo/auth.test.ts\\o.ts', '/work/repo/a\\b/ledger/c.ts'):
                if any(critical.search(c) for c in (census.suite_paths(name, repo)[0], os.path.basename(name))):
                    self.assertTrue(census.is_critical(critical, name, repo))

    def test_the_counters_must_agree_with_the_assertion_records(self):
        """Vitest's JSON: every counter is a tally of assertionResults (`skipped` and `pending` are the pending count)."""
        cases = {
            'positive passed count with no assertions': report(5, suites=[{'name': '/r/a.test.ts', 'status': 'passed',
                                                                         'assertionResults': []}]),
            'fewer passed assertions than the counter': report(5, suites=[{'name': '/r/a.test.ts', 'status': 'passed',
                                                                         'assertionResults': assertions(passed=4)}]),
            'a failed assertion next to green counters': report(
                5, suites=[{'name': '/r/a.test.ts', 'status': 'passed', 'assertionResults': assertions(4, failed=1)}]),
            'a skipped assertion hidden as passed': report(
                5, suites=[{'name': '/r/a.test.ts', 'status': 'passed', 'assertionResults': assertions(4, pending=1)}]),
            'a todo the counter does not know': report(
                5, suites=[{'name': '/r/a.test.ts', 'status': 'passed', 'assertionResults': assertions(5, todo=1)}]),
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                self.put('web#test.json', value)
                with self.assertRaisesRegex(census.CensusError, 'assertion'):
                    self.collect()
                with self.assertRaisesRegex(census.CensusError, 'assertion'):
                    self.collect(green=False)  # a red job's evidence is read as strictly

    def test_a_malformed_assertion_record_is_an_error(self):
        good = assertions(passed=5)
        for label, bad in {'not an object': 'passed', 'no status': {'title': 'x'}, 'a numeric status': {'status': 1},
                           'an unknown status': {'status': 'sort-of-passed'}, 'null': None}.items():
            with self.subTest(case=label):
                suite = {'name': '/r/a.test.ts', 'status': 'passed', 'assertionResults': good[:4] + [bad]}
                self.put('web#test.json', report(5, suites=[suite]))
                with self.assertRaisesRegex(census.CensusError, 'assertion'):
                    self.collect()

    def test_a_failed_suite_is_red_even_when_the_counters_look_green(self):
        suite = {'name': '/r/a.test.ts', 'status': 'failed', 'message': 'import error',
                 'assertionResults': assertions(passed=5)}
        self.put('web#test.json', report(5, suites=[suite], numFailedTestSuites=0))
        self.refuses('not green')
        self.put('web#test.json', report(5, numFailedTestSuites=1))
        self.refuses('not green')
        self.put('web#test.json', {k: v for k, v in report(5).items() if k != 'numFailedTestSuites'})
        with self.assertRaises(census.CensusError):
            self.collect()

    def test_a_pending_record_is_never_green(self):
        """A `pending` record is a test that never finished (Vitest 4.1.5 also emits it for run/queued
        states and counts those in numPendingTests). A green job may not contain one."""
        suite = {'name': '/r/a.test.ts', 'status': 'passed',
                 'assertionResults': assertions(passed=5) + [{'status': 'pending'}]}
        self.put('web#test.json', report(5, suites=[suite], numTotalTests=6))  # counters leave it out: red job only
        self.refuses('never ran')
        metrics, _ = self.collect(green=False)  # a red job still reports what it has
        self.assertEqual(metrics['tests_passed'], 5)
        self.put('web#test.json', report(5, pending=1, suites=[suite], numTotalTests=6))  # counters count it: mismatch
        with self.assertRaisesRegex(census.CensusError, 'assertion'):
            self.collect()
        with self.assertRaisesRegex(census.CensusError, 'assertion'):
            self.collect(green=False)

    def test_history_must_be_complete_for_green_and_refuses_unsafe_files(self):
        self.write_history([history_row('lint'), history_row('typecheck')])
        self.refuses('wrong number')
        self.write_history([history_row('lint'), history_row('typecheck'), history_row('test', log_dir=None)])
        self.refuses('no log directory')
        self.write_history([history_row('lint'), history_row('typecheck'), history_row('test', log_dir='/etc')])
        self.refuses('outside the runs root')
        self.write_history()
        (self.repo / '.preflight-history.jsonl').rename(self.root / 'h')
        (self.repo / '.preflight-history.jsonl').symlink_to(self.root / 'h')
        self.refuses('cannot open')

    def test_a_red_job_reports_the_evidence_it_has(self):
        self.write_history([history_row('lint', failed_tasks=['@x/web#lint'])])
        metrics, failed = self.collect(green=False)
        self.assertEqual((failed, metrics['lint_s'], metrics['tests_passed']), (['@x/web#lint'], 7, None))
        # Strictness still holds for a red job: an unsafe report is not quietly dropped.
        self.write_history()
        (self.reports / 'db#test.json').unlink()
        (self.reports / 'db#test.json').symlink_to(self.root / 'nowhere')
        with self.assertRaises(census.CensusError):
            self.collect(green=False)

    def test_failed_tests_are_named_and_bounded(self):
        rows = [history_row('lint'), history_row('typecheck'),
                history_row('test', log_dir=str(self.log_dir),
                            failed_tests=[{'task': '@x/db#test:db', 'file': 'a.test.ts', 'name': 'S > works'},
                                          {'task': '@x/db#test:db', 'file': 'b.test.ts', 'name': None}])]
        self.write_history(rows)
        metrics, _ = self.collect(green=False)
        self.assertEqual(metrics['failed_tests'], ['@x/db#test:db :: a.test.ts :: S > works',
                                                   '@x/db#test:db :: b.test.ts'])

    def test_warm_needs_every_phase_row_in_all_mode(self):
        self.write_history(operation_mode='all')
        self.assertEqual(self.collect(operation='warm')[0]['reports'], 2)
        self.write_history(operation_mode='fail_fast')
        with self.assertRaises(census.CensusError):
            self.collect(operation='warm')

    def test_the_worker_runs_the_census_as_the_project_user_and_checks_the_answer(self):
        worker = load_worker()
        worker.RUNS_ROOT = str(self.runs)
        worker.REPO = self.repo
        worker.PROJECT_HOME = self.root
        request = {'operation': 'checks', 'required': {'required_reports': {'web#test.json': 1},
                                                       'critical_suite_pattern': None}}
        state = {'commit': COMMIT}
        with as_current_user(worker):
            metrics, failed = worker.run_census(request, state, True)
            self.assertEqual((metrics['tests_passed'], failed), (5, []))
            self.assertEqual(set(metrics), set(worker.empty_metrics()))
            (self.reports / 'web#test.json').unlink()
            with self.assertRaisesRegex(AssertionError, 'required test report is missing'):
                worker.run_census(request, state, True)
            with patch.object(worker, 'as_user', return_value=subprocess.CompletedProcess([], 0, b'[]')), \
                    self.assertRaisesRegex(AssertionError, 'unreadable'):
                worker.run_census(request, state, True)
            wrong = subprocess.CompletedProcess([], 0, json.dumps({'metrics': {'x': 1}, 'failed_tasks': []}).encode())
            with patch.object(worker, 'as_user', return_value=wrong), \
                    self.assertRaisesRegex(AssertionError, 'wrong fields'):
                worker.run_census(request, state, True)

    def test_the_required_profile_decides_the_census_not_the_commit(self):
        worker = load_worker()
        none_config = {'checks': {'census': 'none'}}
        self.assertEqual(worker.census_name(none_config, {'required': {'census': 'preflight-history'}}),
                         'preflight-history')
        self.assertEqual(worker.census_name(none_config, {'required': None}), 'none')

    # Per-task times from the job's Turbo --summarize run summaries (<repo>/.turbo/runs/<id>.json).
    RUN_A, RUN_B = '3M1vpSkjeVy8x2eGAT88LvLWCtA', '3M1vq0aaaaaaaaaaaaaaaaaaaaa'

    def task(self, task_id, seconds, status='MISS', exit_code=0, **execution):
        timing = {'startTime': 1_000_000, 'endTime': 1_000_000 + round(seconds * 1000), 'exitCode': exit_code}
        return {'taskId': task_id, 'hash': 'f' * 16, 'inputs': {'a.ts': 'b' * 40}, 'cache': {'status': status},
                'execution': {**timing, **execution}}

    def summarize(self, tasks, name=RUN_A):
        runs = self.repo / '.turbo' / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        (runs / (name + '.json')).write_text(tasks if isinstance(tasks, str) else json.dumps({'id': name, 'tasks': tasks}))

    def times(self, **options):
        return self.collect(**options)[0].get('task_times')

    def test_task_times_list_each_task_with_cache_status_seconds_and_exit_code_slowest_first(self):
        self.summarize([self.task('@x/web#lint', 12.4), self.task('@x/web#test', 512.6, exit_code=1),
                        self.task('//#test:scripts', 0.2, status='HIT')])
        self.assertEqual(self.times(green=False), [
            {'task': '@x/web#test', 'cache': 'MISS', 'seconds': 513, 'exit_code': 1},
            {'task': '@x/web#lint', 'cache': 'MISS', 'seconds': 12, 'exit_code': 0},
            {'task': '//#test:scripts', 'cache': 'HIT', 'seconds': 0, 'exit_code': 0}])

    def test_without_summaries_the_metrics_have_no_task_times_so_old_receipts_keep_their_shape(self):
        self.assertNotIn('task_times', self.collect()[0])
        self.summarize('not json')
        self.assertNotIn('task_times', self.collect()[0])

    def test_task_times_join_every_phase_summary_and_list_a_task_once_as_the_run_that_did_the_work(self):
        self.summarize([self.task('@x/web#lint', 10), self.task('@x/db#build', 36, status='MISS')], self.RUN_A)
        self.summarize([self.task('@x/web#test', 90), self.task('@x/db#build', 0, status='HIT')], self.RUN_B)
        self.assertEqual({t['task']: (t['cache'], t['seconds']) for t in self.times()},
                         {'@x/web#test': ('MISS', 90), '@x/web#lint': ('MISS', 10), '@x/db#build': ('MISS', 36)})

    def test_task_times_keep_at_most_128_tasks_and_drop_the_fastest(self):
        self.summarize([self.task(f'p#t{n}', n) for n in range(200)])
        kept = self.times()
        self.assertEqual((len(kept), kept[0]['seconds'], kept[-1]['seconds']), (census.MAX_TASK_TIMES, 199, 72))

    def test_task_times_stay_within_a_byte_budget_whatever_the_task_names(self):
        self.summarize([self.task(f'@scope/{"x" * 140}{n:03d}#test', 500 - n) for n in range(128)])
        kept = self.times()
        self.assertLess(len(kept), census.MAX_TASK_TIMES)
        self.assertLessEqual(len(json.dumps(kept)), census.MAX_TASK_TIMES_BYTES)

    def test_a_bad_summary_or_task_is_left_out_and_never_fails_a_green_job(self):
        good = self.task('@x/web#test', 40)
        self.summarize([good, {'taskId': 'a b', 'cache': {'status': 'MISS'}, 'execution': {'startTime': 0, 'endTime': 1}},
                        self.task('p#a', 1, status='SKIPPED'), self.task('p#b', 1, startTime='x'),
                        self.task('p#c', -1), self.task('p#d', 3 * 3600), self.task('p#e', 1, exit_code=True),
                        {'taskId': 'p#f', 'cache': {'status': 'MISS'}}, 'junk', None], self.RUN_A)
        self.summarize('{"tasks": 5}', self.RUN_B)
        self.summarize([good], 'not a run id')
        metrics = self.collect()[0]  # a green job: nothing above raises
        self.assertEqual([t['task'] for t in metrics['task_times']], ['@x/web#test', 'p#e'])
        self.assertIsNone(metrics['task_times'][1]['exit_code'])  # a boolean is not an exit code
        self.assertEqual(metrics['tests_passed'], 5)

    def test_a_symlinked_or_oversized_summary_or_runs_directory_is_not_read(self):
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps({'tasks': [self.task('p#t', 5)]}))
        runs = self.repo / '.turbo' / 'runs'
        runs.mkdir(parents=True)
        (runs / (self.RUN_A + '.json')).symlink_to(outside)
        self.assertNotIn('task_times', self.collect()[0])
        (runs / (self.RUN_A + '.json')).unlink()
        self.summarize([self.task('p#t', 5)])
        with patch.object(census, 'MAX_SUMMARY_BYTES', 10):
            self.assertNotIn('task_times', self.collect()[0])
        (runs / (self.RUN_A + '.json')).unlink()
        runs.rmdir()
        runs.parent.rmdir()
        (self.repo / '.turbo').symlink_to(self.root)  # the directory itself is a symlink
        self.summarize([self.task('p#t', 5)], 'unused')
        self.assertNotIn('task_times', self.collect()[0])

    def test_a_red_job_with_a_short_history_still_reports_task_times(self):
        self.write_history([history_row('lint'), history_row('typecheck')])
        self.summarize([self.task('@x/web#typecheck', 70, exit_code=2)])
        metrics, _ = self.collect(green=False)
        self.assertEqual(metrics['task_times'], [{'task': '@x/web#typecheck', 'cache': 'MISS', 'seconds': 70, 'exit_code': 2}])

    def test_the_worker_passes_task_times_through_and_refuses_a_malformed_list(self):
        worker = load_worker()
        worker.RUNS_ROOT = str(self.runs)
        worker.REPO = self.repo
        worker.PROJECT_HOME = self.root
        request = {'operation': 'checks', 'required': {'required_reports': {}, 'critical_suite_pattern': None}}
        self.summarize([self.task('@x/web#test', 30)])
        with as_current_user(worker):
            metrics, _ = worker.run_census(request, {'commit': COMMIT}, True)
            self.assertEqual(metrics['task_times'], [{'task': '@x/web#test', 'cache': 'MISS', 'seconds': 30, 'exit_code': 0}])
            self.assertEqual(set(metrics), set(worker.empty_metrics()) | {'task_times'})
            for bad in ('x', [0] * 129):
                answer = {'metrics': {**metrics, 'task_times': bad}, 'failed_tasks': []}
                with patch.object(worker, 'as_user', return_value=subprocess.CompletedProcess([], 0, json.dumps(answer).encode())), \
                        self.assertRaisesRegex(AssertionError, 'bad task time list'):
                    worker.run_census(request, {'commit': COMMIT}, True)

    def runs_dir(self):
        runs = self.repo / '.turbo' / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        return runs

    def test_a_fifo_named_like_a_summary_is_refused_without_waiting_for_a_writer(self):
        os.mkfifo(self.runs_dir() / (self.RUN_B + '.json'))
        self.summarize([self.task('@x/web#test', 40)], self.RUN_A)
        began = time.monotonic()
        metrics = self.collect()[0]  # a blocking open would hang here until the test runner was killed
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual([t['task'] for t in metrics['task_times']], ['@x/web#test'])  # the real summary still counts
        (self.runs_dir() / (self.RUN_A + '.json')).unlink()
        self.assertNotIn('task_times', self.collect()[0])

    def test_a_fifo_named_like_a_test_report_is_a_census_error_not_a_hang(self):
        (self.reports / 'web#test.json').unlink()
        os.mkfifo(self.reports / 'web#test.json')
        began = time.monotonic()
        self.refuses('not a regular file')
        self.assertLess(time.monotonic() - began, 5)

    def test_task_times_scan_a_bounded_number_of_directory_entries_and_read_a_bounded_number_of_files(self):
        runs = self.runs_dir()
        for n in range(30):
            (runs / f'3M1v{n:03d}aaaaaaaaaaaaaaaa.json').write_text(json.dumps({'tasks': [self.task(f'p#t{n}', n + 1)]}))
        seen, reads = [], []
        real_scandir, real_read = os.scandir, census.read_file

        class Counting:
            def __init__(self, inner): self.inner = inner
            def __enter__(self): self.inner.__enter__(); return self
            def __exit__(self, *exc): return self.inner.__exit__(*exc)
            def __iter__(self): return self
            def __next__(self):
                entry = next(self.inner); seen.append(entry.name); return entry

        with patch.object(census, 'MAX_SCAN_ENTRIES', 10), patch.object(census, 'MAX_SUMMARIES', 3), \
                patch.object(census.os, 'scandir', lambda fd: Counting(real_scandir(fd))), \
                patch.object(census, 'read_file', lambda *a: reads.append(a[1]) or real_read(*a)):
            reads.clear()
            times = self.times()
        self.assertEqual((len(seen), len([r for r in reads if r.startswith('3M1v')])), (10, 3))
        self.assertEqual(len(times), 3)

    def test_a_huge_summary_is_not_parsed_and_a_total_byte_budget_stops_the_rest(self):
        runs = self.runs_dir()
        huge = runs / (self.RUN_B + '.json')
        with open(huge, 'wb') as out:
            out.truncate(census.MAX_SUMMARY_BYTES + 1)  # sparse: nothing is written, and nothing may be read
        self.summarize([self.task('@x/web#test', 40)], self.RUN_A)
        parsed, real = [], json.loads
        with patch.object(census.json, 'loads', lambda raw, **kw: parsed.append(len(raw)) or real(raw, **kw)):
            self.assertEqual([t['task'] for t in self.times()], ['@x/web#test'])
        self.assertTrue(parsed and all(size <= census.MAX_SUMMARY_BYTES for size in parsed))  # the huge file never reached the parser
        with patch.object(census, 'MAX_SUMMARIES_BYTES', 10):
            self.assertNotIn('task_times', self.collect()[0])

    def test_a_deeply_nested_summary_is_skipped_and_the_rest_still_count(self):
        self.summarize('[' * 200_000, self.RUN_B)
        self.summarize('{"tasks":' + '[' * 100_000, self.RUN_A.replace('Wt', 'Wb'))
        self.summarize([self.task('@x/web#test', 40)], self.RUN_A)
        self.assertEqual([t['task'] for t in self.times()], ['@x/web#test'])

    def test_duplicate_json_keys_make_a_summary_unusable(self):
        good = json.dumps(self.task('@x/web#test', 40))
        self.summarize('{"tasks": [%s], "tasks": []}' % good, self.RUN_A)
        self.assertNotIn('task_times', self.collect()[0])
        self.summarize('{"tasks": [%s]}' % good.replace('"taskId"', '"taskId": "@x/other#test", "taskId"', 1), self.RUN_A)
        self.assertNotIn('task_times', self.collect()[0])
        self.summarize('{"tasks": [%s]}' % good, self.RUN_A)
        self.assertEqual(len(self.times()), 1)

    def test_a_duplicate_task_in_two_summaries_prefers_the_real_run_when_the_times_tie(self):
        self.summarize([self.task('@x/db#build', 0, status='HIT')], self.RUN_A)
        self.summarize([self.task('@x/db#build', 0, status='MISS')], self.RUN_B)
        self.assertEqual(self.times(), [{'task': '@x/db#build', 'cache': 'MISS', 'seconds': 0, 'exit_code': 0}])
        self.summarize([self.task('@x/db#build', 0, status='MISS')], self.RUN_A)
        self.summarize([self.task('@x/db#build', 0, status='HIT')], self.RUN_B)
        self.assertEqual(self.times()[0]['cache'], 'MISS')  # whichever summary came first or last

    def test_a_summary_with_many_tasks_takes_a_bounded_number_and_prunes_what_it_holds(self):
        self.summarize([self.task(f'p#t{n}', n) for n in range(600)], self.RUN_A)
        with patch.object(census, 'MAX_TASKS_PER_SUMMARY', 50):
            self.assertEqual(len(self.times()), 50)
        with patch.object(census, 'MAX_HELD_TASKS', 20), patch.object(census, 'MAX_TASK_TIMES', 5):
            self.assertEqual([t['seconds'] for t in self.times()], [511, 510, 509, 508, 507])

    def test_any_failure_while_collecting_means_no_task_times_and_never_a_failed_census(self):
        self.summarize([self.task('@x/web#test', 40)])
        real = json.loads

        def failing(error):  # only the summary parse (the one with a duplicate-key hook), not the reports'
            def loads(raw, **kw):
                if 'object_pairs_hook' in kw:
                    raise error
                return real(raw, **kw)
            return loads

        for error in (MemoryError(), RecursionError(), OSError('boom'), RuntimeError('boom'), KeyError('x')):
            with self.subTest(error=type(error).__name__), patch.object(census.json, 'loads', failing(error)):
                metrics, failed = self.collect()  # a green job: still green
                self.assertNotIn('task_times', metrics)
                self.assertEqual(metrics['tests_passed'], 5)
        for target in ('task_time', 'summary_names'):
            with self.subTest(target=target), patch.object(census, target, side_effect=MemoryError()):
                self.assertNotIn('task_times', self.collect()[0])
        with patch.object(census.os, 'scandir', side_effect=MemoryError()):
            self.assertNotIn('task_times', self.collect()[0])

    def test_a_real_memory_limit_is_survived(self):
        # A valid ~3 MB summary under a small address-space limit raised MemoryError out of the census.
        self.summarize([{**self.task(f'p#t{n}', n % 90), 'inputs': {f'f{i}.ts': 'b' * 40 for i in range(60)}}
                        for n in range(400)])
        code = ("import importlib.util,json,resource,sys\n"
                "spec=importlib.util.spec_from_file_location('c',sys.argv[1]);c=importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(c)\n"
                "soft=resource.getrlimit(resource.RLIMIT_AS)[1]\n"
                "import os;used=int(open('/proc/self/statm').read().split()[0])*os.sysconf('SC_PAGE_SIZE')\n"
                "resource.setrlimit(resource.RLIMIT_AS,(used+(int(sys.argv[3])<<20),soft))\n"
                "r=c.read_task_times(sys.argv[2]);print(json.dumps(r is None or len(r)))\n")
        for headroom in (2, 6, 12, 40):
            done = subprocess.run([sys.executable, '-B', '-c', code, str(ROOT / 'desktop_ci' / 'guest' / 'census.py'),
                                   str(self.repo), str(headroom)], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, (headroom, done.stderr[-300:]))


if __name__ == '__main__':
    unittest.main()
