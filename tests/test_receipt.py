"""`desktop-ci verify-receipt`: the union of Argus's checkReceipt and MindHive's desktop_receipt_ok.

A throwaway git repo and receipts built the way `desktop-ci run --require` writes them (and proved so by
protocol.validate_result), so a change to the writer that this check would not follow fails here."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from desktop_ci import config as project_config, protocol, receipt
from tests.helpers import ROOT

GIT_ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
           'GIT_COMMITTER_EMAIL': 't@t', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
BIN = ROOT / 'bin' / 'desktop-ci'

# Argus's shape (examples are per project; the check is the same for both).
PROFILE = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
           'min_tests_passed': 100, 'critical_suite_pattern': '(^|/)ledger/',
           'required_reports': {'@argus+gateway#test.json': 50, '@argus+gateway#test:slow.json': 0}}
STEPS = ['source-import', 'toolchain-install', 'toolchain-verify', 'install', 'build-libs', 'network-proof',
         'application-checks', 'source-identity', 'tracked-source-unchanged']


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], env=GIT_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


REPO = {}


def make_repo(parent: Path, toml: str | None = None) -> Path:
    repo = parent / 'repo'
    git(parent, 'init', '--quiet', '--initial-branch=main', str(repo))
    (repo / 'a.txt').write_text('a\n')
    if toml is not None:
        (repo / '.desktop-ci.toml').write_text(toml)
    git(repo, 'add', '-A')
    git(repo, 'commit', '--quiet', '-m', 'base')
    return repo


class World:
    """A commit with the project's real `.desktop-ci.toml`, so the receipt's steps are `step_names` of it."""

    def __init__(self, parent: Path, project: str):
        parent.mkdir()
        self.project = project
        self.repo = make_repo(parent, (ROOT / 'tests' / 'fixtures' / f'{project}.desktop-ci.toml').read_text())
        self.commit = git(self.repo, 'rev-parse', 'HEAD')
        self.tree = git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.steps = project_config.step_names(
            project_config.parse((self.repo / '.desktop-ci.toml').read_text()), 'checks')


WORLDS = {}


def setUpModule():
    # One read-only repo for every test; a test that adds history makes its own (own_repo).
    scratch = tempfile.TemporaryDirectory()
    REPO['scratch'], REPO['path'] = scratch, make_repo(Path(scratch.name))
    for project in ('argus', 'mindhive'):
        WORLDS[project] = World(Path(scratch.name) / f'world-{project}', project)


def tearDownModule():
    REPO['scratch'].cleanup()


class Case(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        self.repo = REPO['path']
        self.commit = git(self.repo, 'rev-parse', 'HEAD')
        self.tree = git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.profile = copy.deepcopy(PROFILE)
        self.write_profile()
        self.names, self.project = STEPS, 'argus'
        self.receipt = self.build()

    # -- fixtures ---------------------------------------------------------------------------------

    def own_repo(self):
        """A repo this test may add history to; the receipt is rebuilt for it."""
        (self.dir / 'own').mkdir()
        self.repo = make_repo(self.dir / 'own')
        self.commit = git(self.repo, 'rev-parse', 'HEAD')
        self.tree = git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.receipt = self.build()

    def write_profile(self, text=None):
        self.require = self.dir / 'required.json'
        self.require.write_text(json.dumps(self.profile) + '\n' if text is None else text)
        self.pin = hashlib.sha256(self.require.read_bytes()).hexdigest()

    def use_world(self, project):
        """Point the case at a commit that has its project's real config; the receipt follows its steps."""
        world = WORLDS[project]
        self.world, self.repo, self.commit, self.tree = world, world.repo, world.commit, world.tree
        self.names, self.project = world.steps, project
        self.receipt = self.build(project=project, names=world.steps)
        return world

    def build(self, project='argus', operation='checks', names=None):
        steps = [{'name': name, 'exit_code': 0, 'duration_ms': 1000} for name in names or STEPS]
        return {'schema': 3, 'status': 'complete', 'project': project, 'operation': operation,
                'job_id': '0123456789abcdef0123456789abcdef', 'nonce': 'a' * 64,
                'commit': self.commit, 'tree': self.tree, 'lock_sha256': 'b' * 64, 'profile_sha256': 'c' * 64,
                'runner_id': '01234567-89ab-cdef-0123-456789abcdef', 'required_sha256': self.pin,
                'exit_code': 0, 'duration_ms': 480000, 'failed_tasks': [], 'steps': steps,
                'metrics': {'lint_s': 60, 'typecheck_s': 90, 'test_s': 300, 'tests_passed': 200,
                            'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0, 'reports': 2,
                            'cache_hits': None, 'cache_misses': None, 'failed_tests': [],
                            'report_counts': {'@argus+gateway#test.json': 150,
                                              '@argus+gateway#test:slow.json': 50}}}

    def writer_accepts(self, value) -> bool:
        """Would the writer, `protocol.validate_result` itself, accept VALUE for this case's job?

        The expectation is built the way the controller builds it for a run: this case's commit, tree,
        project, profile and pin, the step list its config gives, and the job's own identity."""
        identity = self.build(names=self.names)
        expected = {name: identity[name] for name in protocol.IDENTITIES}
        expected.update(commit=self.commit, tree=self.tree, operation='checks', step_names=self.names,
                        census_required=True, project=self.project, required=self.profile, required_sha256=self.pin)
        try:
            protocol.validate_result(json.dumps(value).encode(), expected, 0)
            return True
        except protocol.ResultError:
            return False

    def write_receipt(self, value=None, text=None):
        path = self.dir / 'receipt.json'
        path.write_text(text if text is not None else json.dumps(self.receipt if value is None else value))
        return path

    def verify(self, *extra, receipt_file=None, commit=None, project='argus', repo=None, as_json=True):
        """(exit, stderr lines, JSON object or None) of verify-receipt in this process."""
        argv = ['--receipt', str(receipt_file or self.dir / 'receipt.json'), '--require', str(self.require),
                '--project', project, '--commit', commit or self.commit, '--repo', str(repo or self.repo), *extra]
        if as_json:
            argv.append('--json')
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = receipt.main(argv)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1, f'stderr must be exactly one line: {err.getvalue()!r}')
        return code, lines[0], (json.loads(out.getvalue()) if as_json and out.getvalue() else None)

    def refuses(self, cause, mutate=None, expect=None, code=3, **kwargs):
        if mutate:
            mutate(self.receipt)
        self.write_receipt()
        got, line, body = self.verify(**kwargs)
        self.assertEqual((got, body['cause']), (code, cause), line)
        self.assertEqual(body['status'], 'invalid' if code == 3 else 'red')
        self.assertIn(cause, line)
        if expect:
            self.assertIn(expect, line)
        return body


class GreenTests(Case):
    def test_a_valid_green_receipt_exits_zero_with_one_line_and_no_cause(self):
        self.write_receipt()
        code, line, body = self.verify()
        self.assertEqual(code, 0)
        self.assertEqual(line, f'desktop-ci verify-receipt: green: argus {self.commit[:12]} job 01234567, 200 tests')
        self.assertEqual((body['status'], body['cause'], body['exit'], body['tree'], body['tests_passed']),
                         ('green', None, 0, self.tree, 200))

    def test_a_receipt_names_the_unit_limits_exactly_when_the_commits_config_asks_for_them(self):
        self.receipt['metrics']['unit'] = {'cpu_percent': 800}
        self.write_receipt()
        self.assertEqual(self.verify()[0], 0)
        (self.dir / 'own').mkdir()
        text = (ROOT / 'tests' / 'fixtures' / 'argus.desktop-ci.toml').read_text().replace('job_seconds = 3300', 'job_seconds = 3300\ncpu_percent = 800')
        self.repo = make_repo(self.dir / 'own', text)
        self.commit, self.tree = git(self.repo, 'rev-parse', 'HEAD'), git(self.repo, 'rev-parse', 'HEAD^{tree}')
        steps = project_config.step_names(project_config.parse(text), 'checks')
        for unit in ({'cpu_percent': 800}, {'cpu_percent': 800, 'memory_gb': 14}, {'cpu_percent': 400}, None):
            self.receipt = self.build(names=steps)
            if unit:
                self.receipt['metrics']['unit'] = unit
            self.write_receipt()
            code, line, body = self.verify()
            with self.subTest(unit=unit):
                self.assertEqual((code, body['cause']), (0, None) if unit == {'cpu_percent': 800} else (3, 'schema'), line)

    def test_task_times_are_optional_data_a_receipt_may_carry_or_leave_out(self):
        self.assertNotIn('task_times', self.receipt['metrics'])  # a receipt from before the field existed
        self.write_receipt()
        self.assertEqual(self.verify()[0], 0)
        self.receipt['metrics']['task_times'] = [
            {'task': '@argus/gateway#test:slow', 'cache': 'MISS', 'seconds': 412, 'exit_code': 0},
            {'task': '//#lint', 'cache': 'HIT', 'seconds': 0, 'exit_code': None}]
        self.write_receipt()
        code, line, body = self.verify()
        self.assertEqual((code, body['status'], body['cause']), (0, 'green', None), line)
        self.receipt['metrics']['task_times'] = []
        self.write_receipt()
        self.assertEqual(self.verify()[0], 0)

    def test_the_fixture_is_what_the_writer_accepts(self):
        # Guards this file's receipts against drift from protocol.validate_result, the writer-side check.
        expected = {key: self.receipt[key] for key in protocol.IDENTITIES | {'project', 'required_sha256'}}
        expected.update(step_names=STEPS, census_required=True, required=PROFILE)
        protocol.validate_result(json.dumps(self.receipt).encode(), expected, 0)

    def test_the_default_repo_is_the_current_directory_and_stdout_is_empty_without_json(self):
        self.write_receipt()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cwd = os.getcwd()
            os.chdir(self.repo)
            try:
                code = receipt.main(['--receipt', str(self.dir / 'receipt.json'), '--require', str(self.require),
                                     '--project', 'argus', '--commit', self.commit])
            finally:
                os.chdir(cwd)
        self.assertEqual((code, out.getvalue()), (0, ''))

    def test_a_warm_receipt_is_good_only_when_warm_is_asked_for(self):
        self.receipt = self.build(operation='warm')
        self.write_receipt()
        self.assertEqual(self.verify('--operation', 'warm')[0], 0)
        self.refuses('schema', expect='operation warm, not checks')

    def test_the_mindhive_example_profile_and_report_floors_of_zero(self):
        # MindHive's gate: a floor of 0 still needs the report to be present.
        text = (ROOT / 'tests' / 'fixtures' / 'mindhive-required.json').read_text()
        self.profile = json.loads(text)
        self.write_profile(text=text)
        counts = {name: 1 for name in self.profile['required_reports']}
        counts['++#test:scripts.json'] = 1000 - (len(counts) - 1)
        self.receipt = self.build(project='mindhive')
        self.receipt['metrics'].update(report_counts=counts, reports=len(counts), tests_passed=1000)
        self.write_receipt()
        self.assertEqual(self.verify(project='mindhive')[0], 0)
        del counts['@second-brain+web#test:live.json']
        counts['++#test:scripts.json'] += 1
        self.receipt['metrics'].update(reports=len(counts))
        self.refuses('census_floor', expect='test:live.json is missing', project='mindhive')


class IdentityTests(Case):
    def test_project_mismatch(self):  # Argus project check; MindHive `.project == $project`
        self.refuses('project_mismatch', lambda r: r.update(project='mindhive'), expect='project mindhive')
        self.receipt = self.build()
        self.refuses('project_mismatch', project='mindhive', expect='project argus')

    def test_commit_mismatch(self):  # Argus `r.commit !== sha` (MindHive had no such check)
        self.refuses('commit_mismatch', lambda r: r.update(commit='1' * 40), expect='111111111111')

    def test_a_commit_the_checkout_does_not_have_cannot_be_matched(self):
        self.receipt['commit'] = '2' * 40
        self.write_receipt()
        code, line, body = self.verify(commit='2' * 40)
        self.assertEqual((code, body['cause']), (3, 'commit_mismatch'), line)
        self.assertIn('not a commit in the repository', line)

    def test_a_tag_object_is_not_a_commit_id(self):
        self.own_repo()
        git(self.repo, 'tag', '-a', 't1', '-m', 't1')
        tag = git(self.repo, 'rev-parse', 't1')
        self.assertNotEqual(tag, self.commit)
        self.write_receipt()
        code, line, body = self.verify(commit=tag)
        self.assertEqual((code, body['cause']), (3, 'commit_mismatch'), line)

    def test_tree_mismatch(self):  # Argus `r.tree !== tree`: a receipt of the right commit id and the wrong tree
        self.refuses('tree_mismatch', lambda r: r.update(tree='3' * 40), expect='333333333333')

    def test_the_tree_comes_from_the_checkout_not_the_receipt(self):
        self.own_repo()
        (self.repo / 'b.txt').write_text('b\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '--quiet', '-m', 'second')
        newer = git(self.repo, 'rev-parse', 'HEAD')
        self.receipt.update(commit=newer)  # this commit's id with the previous commit's tree
        self.write_receipt()
        code, line, body = self.verify(commit=newer)
        self.assertEqual((code, body['cause']), (3, 'tree_mismatch'), line)

    def test_pin_mismatch_against_another_profile(self):  # Argus and MindHive `required_sha256` pin
        self.refuses('pin_mismatch', lambda r: r.update(required_sha256='4' * 64), expect='this required profile')

    def test_a_receipt_of_a_run_without_a_profile_echoes_null_and_is_refused(self):
        self.refuses('pin_mismatch', lambda r: r.update(required_sha256=None))

    def test_the_pin_is_the_files_bytes_so_a_reformatted_profile_is_another_profile(self):
        self.write_receipt()
        self.assertEqual(self.verify()[0], 0)
        self.write_profile(text=json.dumps(self.profile, indent=2))  # same content, other bytes
        self.assertEqual(self.verify()[2]['cause'], 'pin_mismatch')


def red(r, failed=6, code=42):
    """Make receipt `r` a red the way the worker writes one: fail-fast at step index `failed`."""
    r['steps'] = r['steps'][:failed + 1]
    r['steps'][-1]['exit_code'] = code
    r['exit_code'] = code
    r['failed_tasks'] = ['@argus/gateway#test']


class RedTests(Case):
    def red(self, r, failed=6, code=42):
        red(r, failed, code)

    def test_a_coherent_red_is_exit_one_and_names_the_failed_step(self):
        body = self.refuses('step_failed', self.red, code=1, expect='application-checks exited 42')
        self.assertEqual((body['failed_step'], body['failed_tasks'], body['exit']), ('application-checks', ['@argus/gateway#test'], 1))

    def test_a_red_of_another_commit_or_profile_is_invalid_not_red(self):
        # Exit 1 stops a caller's gate (bisect); it must only come from this commit's own result.
        for cause, change in (('commit_mismatch', {'commit': '1' * 40}), ('tree_mismatch', {'tree': '3' * 40}),
                              ('pin_mismatch', {'required_sha256': '4' * 64}), ('project_mismatch', {'project': 'mindhive'})):
            with self.subTest(cause):
                self.receipt = self.build()
                self.red(self.receipt)
                self.refuses(cause, lambda r: r.update(change))

    def test_a_red_exit_code_the_steps_do_not_show_is_invalid(self):  # Argus bats row "red": r.exit_code = 1 only
        self.refuses('schema', lambda r: r.update(exit_code=1), expect='steps do not show the failure')
        self.receipt = self.build()
        self.refuses('schema', lambda r: (self.red(r), r['steps'][2].update(exit_code=1)))

    def test_a_green_that_lists_a_failed_step_is_invalid(self):  # Argus "a step failed"; MindHive `all(.exit_code == 0)`
        self.refuses('step_failed', lambda r: r['steps'][3].update(exit_code=1), expect='step install failed')


class StepTests(Case):
    def test_no_steps(self):  # MindHive `.steps | length > 0`
        self.refuses('missing_step', lambda r: r.update(steps=[]), expect='no steps')

    def test_no_application_checks_step(self):  # Argus names.includes; MindHive index("application-checks")
        self.refuses('missing_step', lambda r: r.update(steps=[s for s in r['steps'] if s['name'] != 'application-checks']),
                     expect='application-checks')

    def test_a_receipt_that_stops_short_of_the_source_identity_steps(self):  # Argus names.at(-1) !== LAST_STEP
        self.refuses('missing_step', lambda r: r['steps'].pop(), expect='tracked-source-unchanged')


class CensusTests(Case):
    ROWS = [  # Argus bats rows and MindHive census_ok clauses
        ('too few tests', lambda m: m.update(tests_passed=99, report_counts={'@argus+gateway#test.json': 49, '@argus+gateway#test:slow.json': 50}), 'floor is 100'),
        ('a failed test', lambda m: m.update(tests_failed=1), 'tests failed'),
        ('failed count missing', lambda m: m.update(tests_failed=None), 'tests failed'),
        ('a skipped critical suite', lambda m: m.update(critical_skipped=1), 'critical suite was skipped'),
        ('a listed failure', lambda m: m.update(failed_tests=['x']), 'failed tests are listed'),
        ('a missing report', lambda m: m.update(report_counts={'@argus+gateway#test:slow.json': 150}, reports=1, tests_passed=150), 'test.json is missing'),
        ('a report below its floor', lambda m: m.update(report_counts={'@argus+gateway#test.json': 40, '@argus+gateway#test:slow.json': 160}), 'below its floor 50'),
        ('a manifest that does not add up', lambda m: m.update(tests_passed=300), 'does not add up'),
        ('a report count that disagrees', lambda m: m.update(reports=3), 'disagrees with the manifest'),
        ('an untimed phase', lambda m: m.update(typecheck_s=None), 'typecheck phase left no timing'),
        ('no manifest', lambda m: m.update(report_counts=None), 'no report manifest'),
        ('no test count', lambda m: m.update(tests_passed=None), 'no test count'),
    ]

    def test_every_census_clause_is_refused(self):
        for name, mutate, expect in self.ROWS:
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('census_floor', lambda r: mutate(r['metrics']), expect=expect)

    def test_the_profile_decides_the_floors(self):
        self.profile['min_tests_passed'] = 201
        self.write_profile()
        self.receipt['required_sha256'] = self.pin
        self.refuses('census_floor', expect='floor is 201')

    def test_the_profile_decides_the_phases(self):
        self.profile['phases'] = ['lint', 'typecheck', 'test', 'e2e']
        self.write_profile()
        self.receipt['required_sha256'] = self.pin
        self.refuses('census_floor', expect='e2e phase left no timing')


class SchemaTests(Case):
    def test_malformed_receipts(self):
        rows = {
            'not an object': lambda: self.write_receipt(text='[]'),
            'not JSON': lambda: self.write_receipt(text='not json'),
            'a repeated key': lambda: self.write_receipt(text='{"schema":3,"schema":3}'),
            'NaN': lambda: self.write_receipt(text='{"duration_ms":NaN}'),
            'empty': lambda: self.write_receipt(text=''),
        }
        for name, write in rows.items():
            with self.subTest(name):
                write()
                code, line, body = self.verify()
                self.assertEqual((code, body['cause']), (3, 'schema'), line)

    def test_shape_and_version_checks(self):
        rows = {
            'schema 2': lambda r: r.update(schema=2),
            'a partial result': lambda r: r.update(status='partial'),
            'an extra field': lambda r: r.update(extra=1),
            'a missing field': lambda r: r.pop('required_sha256'),
            'a malformed commit': lambda r: r.update(commit='abc'),
            'a malformed job id': lambda r: r.update(job_id='x'),
            'a non-integer exit code': lambda r: r.update(exit_code='0'),
            'a boolean exit code': lambda r: r.update(exit_code=False),
            'a malformed pin echo': lambda r: r.update(required_sha256='zz'),
            'steps not a list': lambda r: r.update(steps=None),
            'a step without a name': lambda r: r['steps'].__setitem__(0, {'exit_code': 0}),
            'a bisect receipt': lambda r: r.update(operation='bisect'),
        }
        for name, mutate in rows.items():
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('schema', mutate)

    def test_oversized_missing_symlinked_and_non_regular_files(self):
        def oversized(path):
            path.write_text(' ' * 70000)

        def missing(path):
            path.unlink()

        def symlinked(path):
            path.rename(self.dir / 'real.json')
            path.symlink_to(self.dir / 'real.json')

        def directory(path):
            path.unlink()
            path.mkdir()

        for expect, change in (('larger than 65536', oversized), ('not found', missing),
                               ('not a regular file', symlinked), ('not a regular file', directory)):
            with self.subTest(change.__name__):
                path = self.write_receipt()
                change(path)
                code, line, body = self.verify()
                self.assertEqual((code, body['cause']), (3, 'schema'), line)
                self.assertIn(expect, line)
                if path.is_symlink():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()

    @unittest.skipIf(os.geteuid() == 0, 'root reads any file')
    def test_an_unreadable_receipt_is_a_refusal_not_a_crash(self):
        path = self.write_receipt()
        path.chmod(0)
        code, line, body = self.verify()
        self.assertEqual((code, body['cause']), (3, 'schema'), line)
        self.assertIn('cannot read the receipt', line)

    def test_an_unexpected_failure_is_still_exit_three_with_one_line(self):
        self.write_receipt()
        with patch.object(receipt, 'check_receipt', side_effect=RuntimeError('boom')):
            code, line, body = self.verify()
        self.assertEqual((code, body['cause']), (3, 'schema'))
        self.assertIn('RuntimeError', line)
        self.assertNotIn('boom', line)


class FieldValidationTests(Case):
    """Every field is the writer's kind of field before any outcome is believed (Sol review, finding 3).

    The same mutations on a red receipt must be exit 3 too, never exit 1: a red may carry a thin census,
    not a malformed one."""
    ROWS = {
        'a text duration': lambda r: r.update(duration_ms='bad'),
        'a negative duration': lambda r: r.update(duration_ms=-1),
        'a negative pending count': lambda r: r['metrics'].update(tests_pending=-1),
        'a float timing': lambda r: r['metrics'].update(lint_s=1.5),
        'a boolean count': lambda r: r['metrics'].update(tests_passed=True),
        'no metrics': lambda r: r.update(metrics=None),
        'a metric field missing': lambda r: r['metrics'].pop('cache_hits'),
        'an extra metric': lambda r: r['metrics'].update(extra=1),
        'a failed test list that is not a list': lambda r: r['metrics'].update(failed_tests=None),
        'a failed test that is not text': lambda r: r['metrics'].update(failed_tests=[1]),
        'a report manifest that is not an object': lambda r: r['metrics'].update(report_counts=[]),
        'a report named like a path': lambda r: r['metrics'].update(report_counts={'../x': 1}),
        'task times that are not a list': lambda r: r['metrics'].update(task_times={}),
        'task times that are null': lambda r: r['metrics'].update(task_times=None),
        'more than 128 task times': lambda r: r['metrics'].update(task_times=[
            {'task': f'p#t{i}', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0} for i in range(129)]),
        'a task time with an extra field': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0, 'log': 'x'}]),
        'a task time with no exit code field': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': 1}]),
        'a task time that is not an identity': lambda r: r['metrics'].update(task_times=[
            {'task': 'not a task!', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0}]),
        'a repeated task time': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0}] * 2),
        'a task time with a made-up cache status': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MAYBE', 'seconds': 1, 'exit_code': 0}]),
        'a task time in fractional seconds': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': 1.5, 'exit_code': 0}]),
        'a negative task time': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': -1, 'exit_code': 0}]),
        'a task exit code above 255': lambda r: r['metrics'].update(task_times=[
            {'task': 'p#t', 'cache': 'MISS', 'seconds': 1, 'exit_code': 256}]),
        'failed tasks that are not a list': lambda r: r.update(failed_tasks={}),
        'a failed task that is not an identity': lambda r: r.update(failed_tasks=['not a task!']),
        'a repeated failed task': lambda r: r.update(failed_tasks=['a#b', 'a#b']),
        'a step with no duration': lambda r: r['steps'][2].pop('duration_ms'),
        'a step duration that is text': lambda r: r['steps'][2].update(duration_ms='1'),
        'a step name that is not a step name': lambda r: r['steps'][2].update(name='Not A Step!'),
        'a step with an extra field': lambda r: r['steps'][2].update(extra=1),
        'too many steps': lambda r: r['steps'].extend({'name': f'extra-{i}', 'exit_code': 0, 'duration_ms': 1} for i in range(8)),
        'an exit code above 255': lambda r: r.update(exit_code=256),
        'a project that is not text': lambda r: r.update(project=3),
        'a runner id that is not a runner id': lambda r: r.update(runner_id='nope'),
    }

    def test_a_malformed_field_is_schema_exit_three_on_a_green_receipt(self):
        for name, mutate in self.ROWS.items():
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('schema', mutate)

    def test_the_same_malformed_field_is_never_a_red(self):
        for name, mutate in self.ROWS.items():
            with self.subTest(name):
                self.receipt = self.build()
                red(self.receipt)
                self.refuses('schema', mutate)

    def test_a_single_invented_failing_step_is_not_a_red(self):
        # A stub a forger could write: one step that failed, with no duration and nothing before it.
        self.refuses('schema', lambda r: r.update(exit_code=1, steps=[{'name': 'x', 'exit_code': 1}]))
        self.receipt = self.build()
        self.refuses('schema', lambda r: r.update(exit_code=1, steps=[{'name': 'application-checks', 'exit_code': 1, 'duration_ms': 1}]))

    def test_a_red_may_carry_a_thin_census_but_still_exits_one(self):
        # What the writer's validator accepts for a red: null counts and no manifest.
        none = {name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS}
        for mutate in (lambda r: r['metrics'].update(none, report_counts=None, failed_tests=[]),
                       lambda r: r['metrics'].update(tests_failed=3, failed_tests=['a > b'])):
            self.receipt = self.build()
            red(self.receipt)
            self.refuses('step_failed', mutate, code=1)

    def test_failed_tasks_never_verify_green(self):
        # Sol finding 1: the writer refuses a green result that lists failed tasks.
        self.refuses('step_failed', lambda r: r.update(failed_tasks=['@argus/gateway#lint']), expect='lists failed tasks')

    def test_failed_tasks_on_a_coherent_red_are_reported(self):
        self.receipt = self.build()
        red(self.receipt)
        body = self.refuses('step_failed', lambda r: r.update(failed_tasks=['@argus/gateway#test']), code=1)
        self.assertEqual(body['failed_tasks'], ['@argus/gateway#test'])


class StepSequenceTests(Case):
    """The steps are the ordered list the writer produces, with its mandatory source checks (Sol finding 2)."""

    def drop(self, *names):
        return lambda r: r.update(steps=[s for s in r['steps'] if s['name'] not in names])

    def test_each_mandatory_step_missing_from_a_green_receipt(self):
        for name in ('source-import', 'toolchain-install', 'toolchain-verify', 'network-proof',
                     'application-checks', 'source-identity', 'tracked-source-unchanged'):
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('missing_step', self.drop(name), expect=name)

    def test_only_the_check_step_and_the_closing_step(self):
        self.refuses('missing_step', lambda r: r.update(steps=[s for s in r['steps']
                     if s['name'] in ('application-checks', 'tracked-source-unchanged')]))

    def test_repeated_misplaced_and_foreign_steps_are_schema(self):
        rows = {
            'a repeated step': lambda r: r['steps'].insert(4, dict(r['steps'][3])),
            'the check step twice': lambda r: r['steps'].insert(7, dict(r['steps'][6])),
            'the identity steps swapped': lambda r: r['steps'].__setitem__(slice(7, 9), [r['steps'][8], r['steps'][7]]),
            'the check step after the identity step': lambda r: r['steps'].__setitem__(slice(6, 8), [r['steps'][7], r['steps'][6]]),
            'the prelude out of order': lambda r: r['steps'].__setitem__(slice(0, 2), [r['steps'][1], r['steps'][0]]),
            'a step after the closing step': lambda r: r['steps'].append({'name': 'extra', 'exit_code': 0, 'duration_ms': 1}),
            'a step between the check and the identity step': lambda r: r['steps'].insert(7, {'name': 'extra', 'exit_code': 0, 'duration_ms': 1}),
            'a bisect step in a full check': lambda r: r['steps'].insert(7, {'name': 'task-run', 'exit_code': 0, 'duration_ms': 1}),
            'network-proof after the check': lambda r: r['steps'].__setitem__(slice(5, 7), [r['steps'][6], r['steps'][5]]),
        }
        for name, mutate in rows.items():
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('schema', mutate)

    def test_a_project_s_own_steps_may_sit_between_the_fixed_ones(self):
        names = ['source-import', 'toolchain-install', 'toolchain-verify', 'install', 'network-proof',
                 'fixture-database', 'fixture-migrations', 'fixture-environment', 'application-checks',
                 'source-identity', 'tracked-source-unchanged']
        self.receipt['steps'] = [{'name': n, 'exit_code': 0, 'duration_ms': 1} for n in names]
        self.write_receipt()
        self.assertEqual(self.verify()[0], 0)

    def test_a_red_at_any_point_of_the_job_is_exit_one(self):
        for index in range(len(STEPS)):
            with self.subTest(STEPS[index]):
                self.receipt = self.build()
                red(self.receipt, failed=index)
                self.refuses('step_failed', code=1, expect=f'step {STEPS[index]} exited')

    def test_a_red_whose_steps_are_not_a_jobs_steps_is_schema(self):
        rows = {
            'it starts at the check': lambda r: r.update(steps=[{'name': 'application-checks', 'exit_code': 42, 'duration_ms': 1}], exit_code=42),
            'a prelude step skipped': lambda r: r.update(steps=[r['steps'][0], dict(r['steps'][2], exit_code=42)], exit_code=42),
            'a repeated step': lambda r: r.update(steps=[r['steps'][0], r['steps'][0], dict(r['steps'][1], exit_code=42)], exit_code=42),
            'identity before check': lambda r: r.update(steps=r['steps'][:5] + [r['steps'][7], dict(r['steps'][6], exit_code=42)], exit_code=42),
        }
        for name, mutate in rows.items():
            with self.subTest(name):
                self.receipt = self.build()
                self.refuses('schema', mutate)

    def test_the_writer_s_own_step_lists_are_all_accepted(self):
        # The check is derived from config.step_names, not a second hand-written list: whatever the
        # writer can produce, in full or cut short by a failure, must pass, for every example project.
        from desktop_ci import config
        from tests.helpers import sample_config
        configs = [config.parse((ROOT / 'tests' / 'fixtures' / f).read_text()) for f in ('argus.desktop-ci.toml', 'mindhive.desktop-ci.toml')]
        configs.append(sample_config())
        for cfg in configs:
            for operation in config.OPERATIONS:
                if operation == 'bisect' and not cfg['bisect']:
                    continue
                names = config.step_names(cfg, operation)
                with self.subTest(cfg['project'], operation=operation):
                    self.assertIsNone(config.step_order_problem(names, operation, complete=True))
                    for cut in range(1, len(names)):
                        self.assertIsNone(config.step_order_problem(names[:cut], operation, complete=False), names[:cut])
                        self.assertEqual(config.step_order_problem(names[:cut], operation, complete=True)[0], 'missing')


VALUES = [None, '', 'x', -1, True, 1.5, 10**12, [], {}, [1], {'a.json': 1}]
GREEN_CENSUS_FIELDS = ('lint_s', 'typecheck_s', 'test_s', 'tests_passed', 'tests_failed', 'tests_pending',
                       'critical_skipped', 'reports')
MANDATORY = [*project_config.PRELUDE_STEPS, 'network-proof', 'application-checks', *project_config.EPILOGUE_STEPS]


class GreenCensusTests(Case):
    """Sol re-check, finding 1: a green meets the writer's full green census, field by field."""

    def test_every_metric_field_null_mistyped_or_negative_on_a_green_receipt(self):
        checked = 0
        for field in sorted(protocol.METRIC_FIELDS):
            for value in VALUES:
                self.receipt = self.build()
                if self.receipt['metrics'][field] == value and type(self.receipt['metrics'][field]) is type(value):
                    continue
                with self.subTest(field=field, value=value):
                    self.receipt['metrics'][field] = value
                    self.write_receipt()
                    code, line, body = self.verify()
                    checked += 1
                    # cache_hits and cache_misses are the two metrics the writer lets a green leave null.
                    allowed = field in ('cache_hits', 'cache_misses') and value is None
                    self.assertEqual(code == 0, self.writer_accepts(self.receipt), line)
                    self.assertEqual(code, 0 if allowed else 3, line)
                    if value is None and field in GREEN_CENSUS_FIELDS:
                        self.assertEqual(body['cause'], 'census_floor', line)
        self.assertGreater(checked, 100)

    def test_a_null_pending_count_is_the_reported_case(self):
        self.refuses('census_floor', lambda r: r['metrics'].update(tests_pending=None), expect='omitted a phase or test census')

    def test_every_metric_field_may_be_null_on_a_red(self):
        # Nulls stay allowed on a red, where the job stopped before the census; a field of the wrong
        # kind does not (FieldValidationTests).
        for field in sorted(protocol.METRIC_FIELDS - {'failed_tests'}):
            with self.subTest(field):
                self.receipt = self.build()
                red(self.receipt)
                self.receipt['metrics'][field] = None
                self.write_receipt()
                code, line, body = self.verify()
                self.assertEqual((code, self.writer_accepts(self.receipt)), (1, True), line)


class RedStepsTests(Case):
    """Sol re-check, finding 2: a red's steps are a prefix of the job, not a subsequence."""

    def dropped(self, names, drop, cut):
        kept = [n for n in names if n != drop]
        return kept[:cut + 1]

    def cases(self, names):
        for drop in MANDATORY:
            for cut in range(names.index(drop), len(names) - 1):
                yield drop, cut, self.dropped(names, drop, cut)

    def check_every_dropped_mandatory_step(self, names):
        count = 0
        for drop, cut, steps in self.cases(names):
            with self.subTest(drop=drop, stops_at=steps[-1]):
                self.receipt = self.build(names=steps)
                self.receipt.update(exit_code=42, failed_tasks=['@argus/gateway#test'])
                self.receipt['steps'][-1]['exit_code'] = 42
                self.write_receipt()
                code, line, body = self.verify()
                count += 1
                self.assertFalse(self.writer_accepts(self.receipt))
                self.assertEqual((code, body['cause']), (3, 'schema'), line)
        self.assertGreater(count, 10)

    def test_without_the_commits_config_every_mandatory_step_before_the_last_is_required(self):
        self.check_every_dropped_mandatory_step(STEPS)

    def test_with_the_commits_config_for_argus(self):
        self.check_every_dropped_mandatory_step(self.use_world('argus').steps)

    def test_with_the_commits_config_for_mindhive_whose_prepare_steps_hide_a_missing_network_proof(self):
        self.check_every_dropped_mandatory_step(self.use_world('mindhive').steps)

    def test_a_red_that_stops_at_the_projects_own_step_must_still_show_network_proof_first(self):
        world = self.use_world('mindhive')
        index = world.steps.index('fixture-migrations')
        steps = [n for n in world.steps[:index + 1] if n != 'network-proof']
        self.receipt = self.build(project='mindhive', names=steps)
        self.receipt.update(exit_code=42)
        self.receipt['steps'][-1]['exit_code'] = 42
        self.refuses('schema', project='mindhive')

    def test_the_real_prefixes_are_reds(self):
        for project in ('argus', 'mindhive'):
            names = self.use_world(project).steps
            for cut in range(len(names)):
                with self.subTest(project, stops_at=names[cut]):
                    self.receipt = self.build(project=project, names=names[:cut + 1])
                    self.receipt.update(exit_code=42, failed_tasks=[])
                    self.receipt['steps'][-1]['exit_code'] = 42
                    self.write_receipt()
                    code, line, body = self.verify(project=project)
                    self.assertEqual((code, self.writer_accepts(self.receipt)), (1, True), line)


def mutations(receipt):
    """(label, function) pairs, each damaging one field, step or the step list of a receipt."""
    def setter(path, value):
        def apply(r):
            holder = r
            for key in path[:-1]:
                holder = holder[key]
            holder[path[-1]] = value
        return apply

    def deleter(path):
        def apply(r):
            holder = r
            for key in path[:-1]:
                holder = holder[key]
            holder.pop(path[-1], None)
        return apply

    for key in sorted(protocol.RESULT_FIELDS):
        yield f'delete {key}', deleter([key])
        for value in VALUES:
            yield f'{key}={value!r}', setter([key], value)
    for key in sorted(protocol.METRIC_FIELDS):
        yield f'delete metrics.{key}', deleter(['metrics', key])
        for value in VALUES:
            yield f'metrics.{key}={value!r}', setter(['metrics', key], value)
    for i in range(len(receipt['steps'])):
        yield f'drop step {i}', lambda r, i=i: r['steps'].pop(i)
        yield f'repeat step {i}', lambda r, i=i: r['steps'].insert(i, dict(r['steps'][i]))
        if i + 1 < len(receipt['steps']):
            yield f'swap steps {i}', lambda r, i=i: r['steps'].__setitem__(slice(i, i + 2), [r['steps'][i + 1], r['steps'][i]])
        for value in (1, 42, None, -1):
            yield f'step {i} exit={value!r}', setter(['steps', i, 'exit_code'], value)
        yield f'step {i} without duration', deleter(['steps', i, 'duration_ms'])
        yield f'step {i} renamed', setter(['steps', i, 'name'], 'renamed-step')
    yield 'failed task on a green', setter(['failed_tasks'], ['@argus/gateway#lint'])
    yield 'an extra field', setter(['extra'], 1)
    yield 'no steps', setter(['steps'], [])
    yield 'steps reversed', lambda r: r['steps'].reverse()
    yield 'overall red only', setter(['exit_code'], 1)


class WriterParityTests(Case):
    """The binding property: verify-receipt exits 0 or 1 ONLY for a receipt `protocol.validate_result` accepts.

    `writer_accepts` calls the writer's own validator, the function `remote.run_locked` applies to a job
    it ran, with the expectation the controller would have built. Nothing here copies a rule, so a change
    to the writer that verify-receipt does not follow fails this test. And since verify-receipt ends by
    calling the same function (`receipt.writer_accepts`), the property holds by construction as well."""

    def run_family(self, project):
        world = self.use_world(project)
        green = copy.deepcopy(self.receipt)
        bases = {'green': green}
        for index in range(len(world.steps) - 1):
            base = copy.deepcopy(green)
            red(base, failed=index)
            bases[f'red at {world.steps[index]}'] = base
        tally = {0: 0, 1: 0, 3: 0}
        accepted = 0
        facts = (world.tree, project_config.parse((world.repo / '.desktop-ci.toml').read_text()))
        with patch.object(receipt, 'repo_facts', return_value=facts):
            for base_name, base in bases.items():
                # The step families on every base; the field families on a few, since they do not depend on position.
                for label, mutate in mutations(base):
                    if base_name not in ('green', 'red at toolchain-verify', 'red at application-checks') \
                            and not (label.startswith(('drop step', 'repeat step', 'swap steps', 'step '))
                                     or label in ('no steps', 'steps reversed')):
                        continue
                    variant = copy.deepcopy(base)
                    try:
                        mutate(variant)
                    except (IndexError, KeyError):
                        continue
                    self.write_receipt(variant)
                    code, line, _ = self.verify(project=project, as_json=False)
                    ok = self.writer_accepts(variant)
                    tally[code] += 1
                    accepted += ok
                    if code in (0, 1):
                        self.assertTrue(ok, f'{base_name}: {label}: verify-receipt exit {code} but the writer refuses: {line}')
                    # The converse, with one deliberate exception: a variant the writer accepts must not be refused.
                    if ok:
                        self.assertIn(code, (0, 1), f'{base_name}: {label}: the writer accepts but verify-receipt refuses: {line}')
        return tally, accepted

    def test_verify_receipt_never_exits_0_or_1_for_a_receipt_the_writer_refuses(self):
        total = 0
        for project in ('argus', 'mindhive'):
            with self.subTest(project):
                tally, accepted = self.run_family(project)
                total += sum(tally.values())
                # Not vacuous: green, red and refused outcomes, and writer-accepted variants, all occur.
                self.assertTrue(all(tally[code] > 0 for code in tally), tally)
                self.assertGreater(accepted, 20)
        self.assertGreater(total, 3000)


class UsageTests(Case):
    def usage(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = receipt.main(argv)
        self.assertEqual(code, 2, err.getvalue())
        self.assertEqual(len(err.getvalue().splitlines()), 1, err.getvalue())
        self.assertEqual(out.getvalue(), '')  # no JSON for a usage error: its cause set is only for 0, 1 and 3
        return err.getvalue()

    def base(self, **changes):
        args = {'--receipt': str(self.dir / 'receipt.json'), '--require': str(self.require), '--project': 'argus',
                '--commit': self.commit, '--repo': str(self.repo)}
        args.update(changes)
        return [x for pair in args.items() if pair[1] is not None for x in pair]

    def test_missing_arguments_and_unknown_flags(self):
        self.write_receipt()
        self.assertIn('--commit', self.usage([a for a in self.base(**{'--commit': None})] + ['--json']))
        self.assertIn('unrecognized', self.usage(self.base() + ['--bogus']))
        self.assertIn('--operation', self.usage(self.base() + ['--operation', 'bisect']))
        self.usage([])

    def test_the_commit_must_be_a_full_commit_id_never_a_ref(self):
        self.write_receipt()
        for bad in ('HEAD', self.commit[:12], self.commit.upper(), 'main', ''):
            with self.subTest(bad):
                self.assertIn('--commit', self.usage(self.base(**{'--commit': bad})))

    def test_the_project_name_is_checked(self):
        self.assertIn('--project', self.usage(self.base(**{'--project': 'Argus!'})))

    def test_an_unusable_required_profile_is_usage_like_run(self):
        self.write_receipt()
        cases = {
            'missing': lambda: self.require.unlink(),
            'not JSON': lambda: self.require.write_text('nope'),
            'a repeated key': lambda: self.require.write_text('{"version":1,"version":1}'),
            'another version': lambda: self.write_profile(text=json.dumps({**self.profile, 'version': 2})),
            'no test floor': lambda: self.write_profile(text=json.dumps({**self.profile, 'min_tests_passed': 0})),
            'no report floors': lambda: self.write_profile(text=json.dumps({**self.profile, 'required_reports': {}})),
            'no phases': lambda: self.write_profile(text=json.dumps({**self.profile, 'phases': []})),
            'oversized': lambda: self.require.write_text(' ' * 70000),
        }
        for name, setup in cases.items():
            with self.subTest(name):
                self.write_profile()
                setup()
                self.assertIn('required profile', self.usage(self.base()))


class CommandLineTests(Case):
    def run_cli(self, *argv, cwd=None):
        return subprocess.run([str(BIN), 'verify-receipt', *argv], cwd=cwd, capture_output=True, text=True,
                              env={**os.environ, 'HOME': str(self.dir)})

    def test_exit_codes_one_stderr_line_and_json_on_stdout(self):
        self.write_receipt()
        green = self.run_cli('--receipt', str(self.dir / 'receipt.json'), '--require', str(self.require),
                             '--project', 'argus', '--commit', self.commit, '--json', cwd=self.repo)
        self.assertEqual((green.returncode, len(green.stderr.splitlines())), (0, 1), green.stderr)
        self.assertEqual(json.loads(green.stdout)['status'], 'green')
        self.receipt['tree'] = '3' * 40
        self.write_receipt()
        bad = self.run_cli('--receipt', str(self.dir / 'receipt.json'), '--require', str(self.require),
                           '--project', 'argus', '--commit', self.commit, '--json', '--repo', str(self.repo))
        self.assertEqual((bad.returncode, json.loads(bad.stdout)['cause']), (3, 'tree_mismatch'))
        usage = self.run_cli('--receipt', 'x')
        self.assertEqual((usage.returncode, len(usage.stderr.splitlines()), usage.stdout), (2, 1, ''))

    def test_it_is_listed_in_the_tools_help_and_has_its_own_help(self):
        top = subprocess.run([str(BIN), '--help'], capture_output=True, text=True)
        self.assertIn('verify-receipt', top.stdout)
        own = self.run_cli('--help')
        self.assertEqual(own.returncode, 0)
        self.assertIn('Exit status', own.stdout)

    def test_the_documented_cause_set_is_the_stable_one(self):
        self.assertEqual(set(receipt.CAUSES), {'commit_mismatch', 'tree_mismatch', 'pin_mismatch', 'project_mismatch',
                                               'missing_step', 'step_failed', 'census_floor', 'schema',
                                               'carried_refused'})  # step 6 added the last one
        for cause in receipt.CAUSES:
            self.assertIn(cause, receipt.__doc__)


if __name__ == '__main__':
    unittest.main()
