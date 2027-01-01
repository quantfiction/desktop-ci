"""The run log copy of a job (recording.py): what it keeps, and that it can't touch the job's outcome."""
from __future__ import annotations

import base64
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
import zlib

from desktop_ci import recording, remote
from tests.helpers import ROOT
from tests.test_remote import ControllerFixture

GUEST = ROOT / 'desktop_ci' / 'guest'


def answer(reports, unread=0, steps=()):
    raw = json.dumps({'reports': reports, 'steps': steps, 'unread': unread}).encode()
    return 'CI_DESKTOP_TESTS: ' + base64.b64encode(zlib.compress(raw)).decode()


def report(**change):
    tests = [['a > works', 'passed', 1.25], ['a > password=hunter22', 'failed', None]]
    file = {'file': 'src/a.test.ts', 'result': 'failed', 'duration_ms': 9.96, 'tests': tests}
    return {'task': '@x/app#test', 'success': False, 'duration_ms': 20, 'files': [{**file, **change}]}


class RecordingTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        self.log = self.root / 'log'
        self.log.mkdir()

    def enable(self, target=None):
        config = self.root / 'config' / 'desktop-ci'
        config.mkdir(parents=True)
        (config / 'config.toml').write_text(f'record_runs = "{target or self.log}"\n')

    def job(self, rows, exit_code=0):
        """Run one job whose guest then answers the second command with ROWS; (exit, commands sent, stderr)."""
        sent = []

        def transport(host, command, data, timeout, on_line=None):
            sent.append(json.loads(data))
            if len(sent) > 1:
                self.assertTrue(self.result_file.exists(), 'the result must be written first')
                return rows() if callable(rows) else (0, [rows])
            return 0, [self.result_for(sent[0], exit_code)]
        remote.tailscale = transport
        with contextlib.redirect_stderr(io.StringIO()) as err:
            return remote.run(self.args()), sent, err.getvalue()

    def test_off_by_default_and_then_the_guest_is_asked_nothing_more(self):
        code, sent, _ = self.job(answer([report()]))
        self.assertEqual((code, len(sent), list(self.log.iterdir())), (remote.EXIT_GREEN, 1, []))

    def test_a_job_leaves_its_run_and_every_test(self):
        self.enable()
        code, sent, _ = self.job(answer([report()], steps=[['types', 1234.4], ['bad', -1], ['none', None], ['token=abc', 5]]), exit_code=1)
        folder = self.log / ('desktop-' + sent[0]['job_id'])
        self.assertEqual((code, list(self.log.iterdir())), (remote.EXIT_RED, [folder]))
        run = json.loads((folder / 'run.json').read_text())
        self.assertEqual((run['id'], run['machine'], run['project'], run['commit'], run['result'], run['exit_code']),
                         ('desktop:' + sent[0]['job_id'], 'desktop', 'demo', self.sha, 'failed', 1))
        self.assertEqual([(s['name'], s['duration_ms']) for s in run['steps'] if s['kind'] == 'step'][-2:],
                         [('types', 1234), ('token=***', 5)])
        tests = json.loads((folder / 'tests-1.json').read_text())
        self.assertEqual((tests['lane'], tests['files'][0]['file'], tests['files'][0]['duration_ms']),
                         ('@x/app#test', 'src/a.test.ts', 10.0))
        self.assertEqual([(t['name'], t['result'], t['duration_ms']) for t in tests['files'][0]['tests']],
                         [('a > works', 'passed', 1.2), ('a > password=***', 'failed', None)])

    def test_nothing_that_goes_wrong_here_changes_the_result(self):
        self.enable()

        def broken():
            raise RuntimeError('transport')
        cases = {'transport raises': broken, 'transport fails': lambda: (255, []), 'no answer': lambda: (0, ['hello']),
                 'two answers': lambda: (0, [answer([report()])] * 2), 'not base64': 'CI_DESKTOP_TESTS: ?',
                 'a time that is no number': answer([report(duration_ms='5')]), 'an unknown result': answer([report(result='fine')]),
                 'a name that is no text': answer([report(file={'a': 1})]),
                 'unpacks to more than allowed': answer([report(file='a' * (recording.MAX_ROWS + 1))])}
        for name, rows in cases.items():
            with self.subTest(case=name):
                self.result_file.unlink(missing_ok=True)
                code, sent, err = self.job(rows)
                self.assertEqual(code, remote.EXIT_GREEN)
                self.assertEqual(json.loads(self.result_file.read_text())['exit_code'], 0)
                self.assertIn('without its tests', err)  # said, and the job itself is still recorded
                self.assertEqual([f.name for f in (self.log / ('desktop-' + sent[0]['job_id'])).iterdir()], ['run.json'])
        config = self.root / 'config' / 'desktop-ci' / 'config.toml'
        for name, text in (('a missing folder', f'record_runs = "{self.root / "nope"}"'), ('a relative one', 'record_runs = "log"'),
                           ('no text', 'record_runs = 1')):
            with self.subTest(case=name):
                config.write_text(text)
                self.assertEqual(self.job(answer([report()]))[0], remote.EXIT_GREEN)
        config.write_text(f'record_runs = "{self.log}"')

        def interrupted():
            raise KeyboardInterrupt
        before = len(list(self.log.iterdir()))
        self.assertEqual(self.job(interrupted)[0], remote.EXIT_GREEN)
        self.assertEqual(len(list(self.log.iterdir())), before)
        config.write_text('')

        def broken_meanwhile(result, code=self.result_for):
            config.write_text('not toml')
            return code(result)
        self.fake(lambda request: (0, [broken_meanwhile(request)]))
        self.assertEqual(self.run_quiet(self.args()), remote.EXIT_GREEN)


    def test_hostile_names_cannot_hold_the_locks(self):
        tests = report(tests=[['a-' * 500, 'passed', 1]] * 1000)
        empty = report(file='a-' * 500, tests=[])
        files = {**empty, 'files': empty['files'] * 1000}
        for slow in (tests, files):
            clock = iter(range(10_000))  # each look at the clock is a second later
            with patch.object(recording.time, 'monotonic', lambda: next(clock)), self.assertRaisesRegex(ValueError, 'too long'):
                recording.parse_rows([answer([slow])], 'every')
            self.assertLess(next(clock), recording.CHECK_SECONDS + 5)

    def test_a_job_that_reused_test_results_is_not_a_full_run(self):
        def chose(carried, *tasks):
            times = [{'task': task, 'cache': cache, 'seconds': 1, 'exit_code': 0} for task, cache in tasks]
            return recording.selection_of({'carried': carried, 'metrics': {'task_times': times}})
        self.assertEqual(chose({}, ('a#test', 'MISS'), ('a#build', 'HIT')), 'every')
        self.assertEqual(chose({'a#test': {}}), 'affected')
        self.assertEqual(chose({}, ('a#test:db', 'HIT')), 'affected')  # a red job: it names nothing it carried


class GuestReaderTests(unittest.TestCase):
    """test_rows.py run as the guest runs it: as -c code, with census.py on stdin."""

    def read(self, suites, sha='a' * 7, log_dir='/tmp/preflight-runs/r1'):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(os.path.realpath(scratch))
            repo = home / 'profiles' / 'p' / 'work' / 'repo'
            vitest = home / 'tmp' / 'preflight-runs' / 'r1' / 'vitest'
            repo.mkdir(parents=True)
            vitest.mkdir(parents=True)
            (repo / '.preflight-history.jsonl').write_text(json.dumps({'sha': sha, 'log_dir': log_dir, 'steps': {'types': 1234, 'build': 5}}) + '\n')
            for name, text in suites(repo).items():
                (vitest / name).write_text(text)
            os.symlink('/etc/hostname', vitest / 'link.json')
            done = subprocess.run([sys.executable, '-I', '-B', '-c', (GUEST / 'test_rows.py').read_text(),
                                   json.dumps({'home': str(home), 'commit': 'a' * 40})],
                                  input=(GUEST / 'census.py').read_text(), capture_output=True, text=True, check=False)
            return done.returncode, done.stdout.splitlines()

    def test_reports_become_rows_the_controller_accepts(self):
        def suites(repo):
            tests = [{'ancestorTitles': ['a', 'b'], 'title': 'c', 'status': 'passed', 'duration': 3.2, 'failureMessages': []},
                     {'ancestorTitles': [], 'title': 'later', 'status': 'todo', 'failureMessages': ['SECRET TEXT']}]
            suite = {'name': f'{repo}/src/a.test.ts', 'status': 'passed', 'startTime': 100, 'endTime': 150.5,
                     'assertionResults': tests, 'message': 'SECRET TEXT'}
            good = json.dumps({'startTime': 90, 'success': True, 'testResults': [suite]})
            return {'@x+app#test.json': good, 'broken#test.json': '{'}
        code, lines = self.read(suites)
        self.assertEqual(code, 0)
        reports, steps, unread = recording.parse_rows(lines, 'every')
        self.assertEqual([(s['name'], s['duration_ms']) for s in steps], [('types', 1234), ('build', 5)])
        self.assertEqual((unread, len(reports), reports[0]['lane'], reports[0]['duration_ms']), (2, 1, '@x/app#test', 60))
        file = reports[0]['files'][0]
        self.assertEqual((file['file'], file['result'], file['duration_ms']), ('src/a.test.ts', 'passed', 50.5))
        self.assertEqual([(t['name'], t['result']) for t in file['tests']], [('a > b > c', 'passed'), ('later', 'skipped')])
        self.assertNotIn('SECRET', json.dumps(reports))

    def test_another_commits_reports_or_a_folder_elsewhere_are_refused(self):
        for change in ({'sha': 'b' * 7}, {'log_dir': '/tmp/other'}, {'log_dir': '/tmp/preflight-runs/../x'}):
            with self.subTest(**change):
                code, lines = self.read(lambda repo: {}, **change)
                self.assertNotEqual(code, 0)
                self.assertEqual(lines, [])


if __name__ == '__main__':
    unittest.main()
