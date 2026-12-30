"""Receipt v4, step 7b: the controller (desktop_ci/remote.py, cachejob.py) for a project that turned the cache on.

The Argus lead's checklist, each with its test here: (1) lock_paths and the lock loop are byte-unchanged; (2) every piece
of ledger work is under `'cache' in config` inside run_locked; (3) --force is refused for a project with no cache; (4) the
request and expected keys of a job without cache are unchanged; (5) the whole Argus-shaped controller corpus (the five
recorded scenarios, with and without DESKTOP_CI_LOCKS) passes with every new path patched to raise."""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop_ci import cachejob, ledger, nightly, protocol, receipt, remote, source
from desktop_ci import config as project_config
from tests import golden_harness as harness
from tests.test_receipt_v4_verify import CACHE_TOML, cache_world, with_profile
from tests.test_receipt_v4_census import task  # noqa: F401  (shared fixtures module must import cleanly)

GOLDEN = json.loads((harness.ROOT / 'tests' / 'golden' / 'old-receipts.json').read_text())

# The machine-wide serialization that callers outside this repo rely on, as it must stay in remote.py.
LOCK_PATHS = r"""def lock_paths(extra: list[str]) -> list[Path]:
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'desktop-ci'
    paths = [state / 'desktop.lock']
    more = list(extra)
    for name in ('DESKTOP_CI_LOCKS', 'BATCH_GATE_DESKTOP_LOCK'):
        more += [p for p in os.environ.get(name, '').split(':') if p]
    return paths + sorted({Path(p).resolve() for p in more})


"""
JOB_LOCK_LOOP = r"""    held = []
    try:
        for path in lock_paths(args.lock):
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(path, 'a')
            held.append(lock)
            say(f'waiting for the desktop lock ({path})')
            fcntl.flock(lock, fcntl.LOCK_EX)
        return run_locked("""
WIPE_LOCK_LOOP = r"""        for path in lock_paths(args.lock):  # the same machine-wide locks a job takes, in the same order
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(path, 'a')
            held.append(lock)
            say(f'waiting for the desktop lock ({path})')
            fcntl.flock(lock, fcntl.LOCK_EX)
"""


class Checklist(unittest.TestCase):
    def test_1_lock_paths_and_the_acquire_loop_are_byte_unchanged(self):
        import inspect
        source_text = inspect.getsource(remote)
        for block in (LOCK_PATHS, JOB_LOCK_LOOP, WIPE_LOCK_LOOP):
            self.assertIn(block, source_text)

    def test_2_the_ledger_work_is_only_reached_through_a_cache_table(self):
        import inspect
        source_text = inspect.getsource(remote.run_locked)
        self.assertIn("if 'cache' in config:", source_text)
        self.assertEqual(source_text.count('cachejob'), 2)  # one import, one call, both under that if
        for name in ('ledger', 'nightly', 'cachejob'):
            self.assertNotIn(f'import {name}', inspect.getsource(remote.run_job))  # the job body imports none of it
            self.assertNotIn(f'{name}.', inspect.getsource(remote.run_job))

    def test_5_the_argus_shaped_corpus_passes_with_every_new_path_patched_to_raise(self):
        def boom(*args, **kwargs):
            raise AssertionError('a new code path ran for a job without [cache]')

        with contextlib.ExitStack() as stack:
            for target, name in ((cachejob, 'run'), (cachejob, 'Tracker'), (cachejob, 'ledger_for'), (cachejob, 'parse_promote'),
                                 (ledger, 'Ledger'), (ledger, 'remove'), (ledger, 'GitProbe'), (nightly, 'main')):
                stack.enter_context(patch.object(target, name, boom))
            corpus = harness.controller_corpus()
        self.assertEqual(corpus, GOLDEN['controller'])  # all five scenarios, locks included, byte for byte

    def test_3_force_is_refused_for_a_project_with_no_cache_and_nothing_is_sent(self):
        for name in ('argus.desktop-ci.toml', 'mindhive.desktop-ci.toml'):
            with self.subTest(config=name):
                drive = Drive(self, toml=harness.fixture_bytes(name).decode(), profile='argus-required.json' if 'argus' in name
                              else 'mindhive-required.json', project=name.split('.')[0])
                result = drive.run(force=True)
                self.assertEqual(result.exit, 2)
                self.assertIn('--force is for a project that turned the cache on', result.stderr)
                self.assertEqual(result.requests, [])

    def test_4_request_and_expected_of_a_job_without_cache_are_unchanged(self):
        # the recorded corpus already pins this (test 5); here the new flags are given and have no effect on such a job
        drive = Drive(self, toml=harness.fixture_bytes('argus.desktop-ci.toml').decode(), profile='argus-required.json',
                      project='argus')
        plain = drive.run()
        again = Drive(self, toml=harness.fixture_bytes('argus.desktop-ci.toml').decode(), profile='argus-required.json',
                      project='argus').run(no_cache=True)
        self.assertEqual((plain.exit, again.exit), (0, 0))
        for key in ('force', 'schema'):
            self.assertNotIn(key, plain.requests[0])
        self.assertEqual(sorted(plain.requests[0]), sorted(again.requests[0]))
        self.assertEqual(plain.expected_keys, again.expected_keys)
        self.assertNotIn('schema', plain.expected_keys)
        self.assertNotIn('force', plain.expected_keys)


class Drive:
    """A real repository and a stubbed transport: what `desktop-ci run` sends and what it does with the answer."""

    def __init__(self, case, *, toml=CACHE_TOML, profile='mindhive-required.json', project='mindhive', paths=None, max_carried=None,
                 unforced_age_hours=None, unforced_greens=None, bounded=True):
        self.case, self.project = case, project
        temp = tempfile.TemporaryDirectory(prefix='controller-')
        case.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state' / 'desktop-ci'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        source.git(self.repo, 'init', '--quiet', '--template=', '--initial-branch=develop')
        source.git(self.repo, 'config', 'user.name', 't')
        source.git(self.repo, 'config', 'user.email', 't@example.invalid')
        self.toml = toml
        self.commits = []
        self.commit({'pnpm-lock.yaml': "lockfileVersion: '9.0'\n", '.desktop-ci.toml': toml, 'packages/x/a.txt': '1',
                     'docs/r.md': '1'})
        raw = json.loads(harness.fixture_bytes(profile))
        if paths is not None:
            raw['force_full_paths'] = paths
        if max_carried is not None:
            raw['max_carried'] = max_carried
        if unforced_age_hours is not None:
            raw['max_unforced_age_hours'] = unforced_age_hours
        if unforced_greens is not None:
            raw['max_unforced_greens'] = unforced_greens
        if bounded and 'cache' in project_config.parse(toml):
            for name, loosest in (('force_full_paths', []), ('max_carried', 64), ('max_unforced_age_hours', 720),
                                  ('max_unforced_greens', 20)):
                raw.setdefault(name, loosest)
        self.profile_raw = (json.dumps(raw, sort_keys=True) + '\n').encode()
        self.required = self.root / 'required.json'
        self.required.write_bytes(self.profile_raw)
        self.config = project_config.parse(toml)
        self.requests = []
        self.mode = {}

    def commit(self, files):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        source.git(self.repo, 'add', '--all')
        source.git(self.repo, 'commit', '--quiet', '-m', 'c')
        sha = source.git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.commits.append(sha)
        return sha

    # ---- the stubbed transport ---------------------------------------------------------------------------------

    def transport(self, host, command, data, timeout, on_line=None):
        request = json.loads(data)
        self.requests.append(request)
        mode = self.mode
        if mode.get('raise'):
            raise mode['raise']
        if mode.get('status', 0) != 0:
            return mode['status'], ['CI_DESKTOP_STAGE: source-import']
        config = project_config.validate({k: v for k, v in request['config'].items()}) if request['config'] else self.config
        names = project_config.step_names(config, request['operation'])
        required = request['required']
        counts = (harness.mindhive_counts(required) if request['project'] == 'mindhive' and required
                  else harness.fixture_json('argus-receipt-green-9d16abbd.json')['metrics']['report_counts'])
        manifest = request['manifest']
        cached = 'cache' in request['config']
        value = {'schema': 4 if cached else 3, 'status': 'complete', 'project': request['project'],
                 'required_sha256': request['required_sha256'], 'job_id': request['job_id'], 'nonce': request['nonce'],
                 'commit': manifest['commit'], 'tree': manifest['tree'], 'lock_sha256': manifest['lock_sha256'],
                 'profile_sha256': request['profile_sha256'], 'operation': request['operation'],
                 'runner_id': request['runner_id'], 'exit_code': 0, 'duration_ms': 1000, 'failed_tasks': [],
                 'steps': [{'name': n, 'exit_code': 0, 'duration_ms': 1} for n in names],
                 'metrics': {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': sum(counts.values()),
                             'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0, 'reports': len(counts),
                             'report_counts': counts, 'cache_hits': 0, 'cache_misses': 4, 'failed_tests': []}}
        if cached:
            forced = request.get('force') is True
            carry = 0 if forced else mode.get('carry', 0)
            value['cache'] = 'forced' if forced else mode.get('cache', 'used')
            value['carried'] = {name: {'hash': '9fb6db39ac2c17cb', 'origin_job': 'a' * 32, 'origin_commit': 'b' * 40}
                                for name in sorted(counts)[:carry]} if value['cache'] == 'used' else {}
        if mode.get('red'):
            cut = names.index('application-checks') + 1
            value.update(exit_code=1, steps=value['steps'][:cut])
            value['steps'][-1]['exit_code'] = 1
            if cached:
                value['carried'] = {}
        lines = ['CI_DESKTOP_STAGE: source-import', 'CI_DESKTOP_RESULT: ' + json.dumps(value)]
        if cached and not mode.get('red'):
            for line in mode.get('promote', ['ok']):
                lines.append(line if line.startswith('CI_DESKTOP_PROMOTE') else
                             'CI_DESKTOP_PROMOTE: ' + json.dumps({'job_id': request['job_id'], 'ok': line == 'ok'}))
        return 0, lines

    # ---- running ---------------------------------------------------------------------------------------------------

    def run(self, *, commit=None, force=False, nightly=False, no_cache=False, operation='checks', env=None, mode=None, require=True):
        self.mode = mode or {}
        sha = commit or self.commits[-1]
        args = argparse.Namespace(repo=str(self.repo), commit=sha, operation=operation, task='@s/web#test' if operation == 'bisect' else None,
                                  result=str(self.root / 'result.json'), config=None, lock=[], project=self.project,
                                  require=str(self.required) if require else None, force=force, nightly=nightly, no_cache=no_cache)
        err, out = io.StringIO(), io.StringIO()
        expected_seen = {}
        real_validate = protocol.validate_result

        def spy(raw, expected, status):
            expected_seen.update(expected)
            return real_validate(raw, expected, status)

        environment = {'XDG_STATE_HOME': str(self.root / 'state'), 'XDG_CONFIG_HOME': str(self.root / 'config'),
                       'DESKTOP_CI_LOCKS': '', 'BATCH_GATE_DESKTOP_LOCK': '', **(env or {})}
        (self.root / 'result.json').unlink(missing_ok=True)
        with patch.dict(os.environ, environment), patch.object(remote, 'tailscale', self.transport), \
                patch.object(protocol, 'validate_result', spy), contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            try:
                code = remote.run(args)
            except SystemExit as stop:
                code = stop.code
        result_file = self.root / 'result.json'
        return Outcome(code, err.getvalue(), json.loads(result_file.read_text()) if result_file.exists() else None,
                       list(self.requests), expected_seen, self)

    def ledger(self):
        return cachejob.ledger_for(self.config, self.project, self.state)  # never the real state directory

    def ledger_data(self):
        return self.ledger().data

    def clear(self):
        self.requests.clear()


class Outcome:
    def __init__(self, exit_code, stderr, result, requests, expected, drive):
        self.exit, self.stderr, self.result, self.requests, self.expected, self.drive = exit_code, stderr, result, requests, expected, drive

    @property
    def expected_keys(self):
        return {k: type(v).__name__ for k, v in sorted(self.expected.items())}

    @property
    def last(self):
        return self.requests[-1]


class CacheJobLifecycle(unittest.TestCase):
    def test_the_first_job_has_no_ledger_so_it_is_forced_and_becomes_the_base(self):
        drive = Drive(self)
        out = drive.run()
        self.assertEqual(out.exit, 0)
        self.assertIn('forced: no ledger', out.stderr)
        self.assertIs(out.last['force'], True)
        self.assertEqual((out.expected['schema'], out.expected['force']), (4, True))
        self.assertEqual((out.result['schema'], out.result['cache'], out.result['carried']), (4, 'forced', {}))
        data = drive.ledger_data()
        self.assertEqual((data['green']['commit'], data['green']['job_id'], data['green']['cache'], data['pending'], data['distrusted']),
                         (drive.commits[-1], out.last['job_id'], 'forced', None, None))
        self.assertEqual(data['green']['tests_passed'], out.result['metrics']['tests_passed'])
        self.assertEqual(data['green']['report_counts'], out.result['metrics']['report_counts'])

    def test_the_next_job_may_carry_and_its_request_has_no_force_key(self):
        drive = Drive(self, paths=['packages/x'])
        drive.run()
        docs = drive.commit({'docs/r.md': '2'})
        out = drive.run(mode={'carry': 2})
        self.assertEqual(out.exit, 0)
        self.assertIn(f'cache: carry allowed (base {drive.commits[0][:8]})', out.stderr)
        self.assertNotIn('force', out.requests[-1])
        self.assertEqual((out.expected['schema'], out.expected['force']), (4, False))
        self.assertEqual((out.result['cache'], len(out.result['carried'])), ('used', 2))
        self.assertEqual(drive.ledger_data()['green']['commit'], docs)  # a non-forced confirmed green is the new base
        self.assertEqual(len(drive.ledger_data()['history']), 2)

    def test_a_forced_path_changed_since_the_base_forces(self):
        drive = Drive(self, paths=['packages/x'])
        drive.run()
        drive.commit({'packages/x/a.txt': '2'})
        out = drive.run()
        self.assertIn('forced: a forced path changed since the base', out.stderr)
        self.assertIs(out.last['force'], True)

    def test_only_a_nightly_job_sends_the_nightly_flag_and_expects_it(self):
        drive = Drive(self, paths=['packages/x'])
        drive.run()
        for kwargs in ({}, {'force': True}):
            out = drive.run(**kwargs)
            self.assertNotIn('nightly', out.requests[-1])
            self.assertNotIn('nightly', out.expected)
        out = drive.run(force=True, nightly=True)
        self.assertEqual((out.exit, out.last['force'], out.last['nightly']), (0, True, True))
        self.assertEqual((out.expected['force'], out.expected['nightly']), (True, True))
        forced = drive.run(force=True).requests[-1]
        self.assertEqual(sorted(set(out.last) - set(forced)), ['nightly'])

    def test_force_max_carried_zero_and_distrust_force(self):
        drive = Drive(self, paths=['packages/x'])
        drive.run()
        self.assertIn('forced: requested', drive.run(force=True).stderr)
        self.assertNotIn('force', drive.run().requests[-1])  # an ordinary job is not forced after a forced green
        drive.ledger().distrust('a nightly disagreed')
        self.assertIn('forced: distrusted: a nightly disagreed', drive.run().stderr)
        self.assertIsNone(drive.ledger_data()['distrusted'])  # its forced green cleared it
        zero = Drive(self, max_carried=0)
        zero.run()
        self.assertIn('forced: the profile allows no carried reports', zero.run().stderr)

    def test_the_profile_bound_on_unforced_greens_forces_a_cold_run_and_the_chain_starts_again(self):
        drive = Drive(self, unforced_greens=2)
        self.assertIn('forced: no ledger', drive.run().stderr)
        for n in (1, 2):  # two unforced greens may follow the forced one
            drive.commit({'docs/r.md': str(10 + n)})
            out = drive.run(mode={'carry': 1})
            self.assertIn('cache: carry allowed', out.stderr)
            self.assertNotIn('force', out.last)
        drive.commit({'docs/r.md': '13'})
        out = drive.run()
        self.assertIn('forced: 2 greens followed the last forced green (max_unforced_greens is 2)', out.stderr)
        self.assertIs(out.last['force'], True)
        self.assertEqual([g['cache'] for g in drive.ledger_data()['history']][:4], ['forced', 'used', 'used', 'forced'])
        drive.commit({'docs/r.md': '14'})
        self.assertIn('cache: carry allowed', drive.run(mode={'carry': 1}).stderr)  # its forced green restarted the count

    def test_the_profile_bound_on_age_forces_when_the_newest_forced_green_is_too_old(self):
        drive = Drive(self, unforced_age_hours=24)
        drive.run()
        drive.commit({'docs/r.md': '2'})
        self.assertIn('cache: carry allowed', drive.run(mode={'carry': 1}).stderr)
        path = drive.state / 'ledger' / 'mindhive.json'
        data = drive.ledger_data()
        old = dict(data['history'][-1], finished_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 25 * 3600)))
        data['history'][-1] = old  # the forced green, as it was 25 hours ago
        path.write_text(json.dumps(data))
        drive.commit({'docs/r.md': '3'})
        out = drive.run()
        self.assertIn('forced: the newest forced green is older than 24 hours (max_unforced_age_hours is 24)', out.stderr)
        self.assertIs(out.last['force'], True)

    def test_an_argus_cache_job_carries_only_under_a_cache_safe_profile_and_only_its_force_list_forces(self):
        toml = harness.fixture_bytes('argus.desktop-ci.toml').decode() + '\n[cache]\nturbo = "2.10.11"\n'
        old = Drive(self, toml=toml, profile='argus-required.json', project='argus', bounded=False)
        self.assertIn('forced: no ledger', old.run().stderr)
        for n in (1, 2):
            old.commit({'docs/r.md': str(10 + n)})
            out = old.run(mode={'carry': 1})
            self.assertIn('forced: the required profile is not cache-safe: it does not state force_full_paths, max_carried, '
                          'max_unforced_age_hours, max_unforced_greens', out.stderr)
            self.assertEqual((out.exit, out.last['force'], out.result['cache'], out.result['carried']), (0, True, 'forced', {}))
        for change, reason in (({'force_full_paths': None}, 'the required profile is not cache-safe: it does not state force_full_paths\n'),
                               ({'max_carried': None}, 'the required profile is not cache-safe: it does not state max_carried\n'),
                               ({'max_unforced_age_hours': None}, 'the required profile is not cache-safe: it does not state max_unforced_age_hours\n'),
                               ({'max_unforced_greens': None}, 'the required profile is not cache-safe: it does not state max_unforced_greens\n'),
                               ({'max_carried': 0}, 'the profile allows no carried reports'),
                               ({'force_full_paths': []}, None)):
            with self.subTest(change=change):
                one = Drive(self, toml=toml, profile='argus-required-cache-candidate.json', project='argus', bounded=False)
                raw = json.loads(one.required.read_bytes())
                for key, value in change.items():
                    if value is None:
                        del raw[key]
                    else:
                        raw[key] = value
                one.required.write_text(json.dumps(raw, sort_keys=True) + '\n')
                one.run()
                one.commit({'docs/r.md': '20'})
                out = one.run(mode={'carry': 1})
                self.assertEqual(out.exit, 0)
                if reason:
                    self.assertIn(f'forced: {reason}', out.stderr)
                    self.assertEqual((out.last['force'], out.result['carried']), (True, {}))
                else:
                    self.assertIn('cache: carry allowed', out.stderr)
                    self.assertEqual((out.last.get('force'), len(out.result['carried'])), (None, 1))
        new = Drive(self, toml=toml, profile='argus-required-cache-candidate.json', project='argus', bounded=False)
        new.run()
        for n, (path, forces) in enumerate((('docs/r.md', False), ('scripts/test.sh', False), ('db/schema.sql', False),
                                            ('packages/x/a.txt', False), ('eslint.config.mjs', True), ('scripts/test.sh', False),
                                            ('packages/test-run-log/src/plugin.ts', True), ('apps/web/.gitignore', True),
                                            ('turbo.json', True), ('db/migrations/1_x.sql', False))):
            new.commit({path: f'# {n}\n'})
            out = new.run(mode={'carry': 1})
            self.assertEqual(out.exit, 0, path)
            if forces:
                self.assertIn('forced: a forced path changed since the base', out.stderr, path)
                self.assertEqual((out.last['force'], out.result['carried']), (True, {}), path)
            else:
                self.assertIn('cache: carry allowed', out.stderr, path)
                self.assertEqual((out.last.get('force'), len(out.result['carried'])), (None, 1), path)

    def test_the_toolchain_identity_and_a_moved_ledger(self):
        drive = Drive(self)
        drive.run()
        data = drive.ledger_data()
        path = drive.state / 'ledger' / 'mindhive.json'
        path.write_text(json.dumps({**data, 'identity': '0' * 64}))
        self.assertIn('another toolchain', drive.run().stderr)
        path.write_text(json.dumps({**data, 'state_dir': '/elsewhere'}))
        self.assertIn('copied or moved', drive.run().stderr)

    def test_bisect_is_schema_4_with_no_ledger_work_and_never_forced(self):
        drive = Drive(self)
        out = drive.run(operation='bisect', require=False)
        self.assertEqual(out.exit, 0)
        self.assertNotIn('force', out.last)
        self.assertEqual((out.expected['schema'], out.expected['force']), (4, False))
        self.assertFalse((drive.state / 'ledger').exists())
        self.assertNotIn('forced:', out.stderr)
        self.assertNotIn('cache: carry', out.stderr)

    def test_a_warm_job_is_a_full_check_with_the_same_ledger_rules(self):
        drive = Drive(self)
        out = drive.run(operation='warm')
        self.assertEqual(out.exit, 0)
        self.assertIn('forced: no ledger', out.stderr)
        self.assertEqual(drive.ledger_data()['green']['job_id'], out.last['job_id'])


class PromoteLine(unittest.TestCase):
    def after(self, lines, *, forced_first=True):
        drive = Drive(self)
        if forced_first:
            drive.run()
        drive.commit({'docs/r.md': '9'})
        out = drive.run(mode={'promote': lines})
        return drive, out

    def test_a_confirmed_promote_advances_the_base(self):
        drive, out = self.after(['ok'])
        self.assertEqual(drive.ledger_data()['green']['commit'], drive.commits[-1])

    def test_anything_else_leaves_a_non_forced_jobs_ledger_alone(self):
        for label, lines in (('not ok', ['bad']), ('missing', []), ('twice', ['ok', 'ok']),
                             ('another job', ['CI_DESKTOP_PROMOTE: {"job_id": "' + 'f' * 32 + '", "ok": true}']),
                             ('non bool', ['CI_DESKTOP_PROMOTE: {"job_id": "x", "ok": "yes"}']),
                             ('extra key', ['CI_DESKTOP_PROMOTE: {"job_id": "x", "ok": true, "z": 1}']),
                             ('junk', ['CI_DESKTOP_PROMOTE: nope'])):
            with self.subTest(label):
                drive, out = self.after(lines)
                self.assertEqual(out.exit, 0)  # the verdict is never changed by it
                self.assertEqual(drive.ledger_data()['green']['commit'], drive.commits[0])
                self.assertIsNone(drive.ledger_data()['pending'])

    def test_an_unconfirmed_forced_job_leaves_a_pending_marker_and_the_next_job_is_forced(self):
        drive = Drive(self)
        out = drive.run(mode={'promote': ['bad']})
        self.assertEqual(out.exit, 0)
        data = drive.ledger_data()
        self.assertEqual((data['green'], data['pending']['job_id']), (None, out.last['job_id']))
        self.assertIn('forced: an earlier forced job did not finish cleanly', drive.run(mode={'promote': ['ok']}).stderr)
        self.assertIsNone(drive.ledger_data()['pending'])  # a forced green clears it

    def test_parse_promote(self):
        job = 'a' * 32
        line = lambda body: ['CI_DESKTOP_RESULT: {}', 'CI_DESKTOP_PROMOTE: ' + json.dumps(body)]
        self.assertIs(cachejob.parse_promote(line({'job_id': job, 'ok': True}), job), True)
        self.assertIs(cachejob.parse_promote(line({'job_id': job, 'ok': False}), job), False)
        for bad in ({'job_id': job, 'ok': 1}, {'job_id': job}, {'job_id': 'b' * 32, 'ok': True}, [], {'job_id': job, 'ok': True, 'x': 1}):
            self.assertIsNone(cachejob.parse_promote(line(bad), job), bad)
        self.assertIsNone(cachejob.parse_promote([], job))
        self.assertIsNone(cachejob.parse_promote(line({'job_id': job, 'ok': True}) * 2, job))
        self.assertIsNone(cachejob.parse_promote(['CI_DESKTOP_PROMOTE: {"ok": true, "ok": true, "job_id": "' + job + '"}'], job))
        self.assertIsNone(cachejob.parse_promote(['CI_DESKTOP_PROMOTE: {"job_id": "' + job + '", "ok": NaN}'], job))


class Outcomes(unittest.TestCase):
    def test_a_red_forced_job_clears_its_own_marker_and_leaves_the_base(self):
        drive = Drive(self)
        drive.run()
        drive.commit({'docs/r.md': '3'})
        out = drive.run(force=True, mode={'red': True})
        self.assertEqual(out.exit, 1)
        data = drive.ledger_data()
        self.assertEqual((data['green']['commit'], data['pending']), (drive.commits[0], None))

    def test_a_red_non_forced_job_changes_nothing(self):
        drive = Drive(self)
        drive.run()
        before = (drive.state / 'ledger' / 'mindhive.json').read_bytes()
        out = drive.run(mode={'red': True})
        self.assertEqual(out.exit, 1)
        self.assertEqual((drive.state / 'ledger' / 'mindhive.json').read_bytes(), before)

    def test_an_unavailable_forced_job_leaves_its_marker_and_writes_no_result(self):
        drive = Drive(self)
        out = drive.run(mode={'status': 124})
        self.assertEqual((out.exit, out.result), (3, None))
        self.assertIsNotNone(drive.ledger_data()['pending'])
        self.assertIn('forced: an earlier forced job did not finish cleanly', drive.run().stderr)

    def test_an_unavailable_non_forced_job_changes_nothing(self):
        drive = Drive(self)
        drive.run()
        before = (drive.state / 'ledger' / 'mindhive.json').read_bytes()
        self.assertEqual(drive.run(mode={'status': 124}).exit, 3)
        self.assertEqual((drive.state / 'ledger' / 'mindhive.json').read_bytes(), before)

    def test_a_controller_interrupted_mid_job_leaves_the_marker_of_a_forced_job(self):
        drive = Drive(self)
        with self.assertRaises(KeyboardInterrupt):
            drive.run(mode={'raise': KeyboardInterrupt()})
        self.assertIsNotNone(drive.ledger_data()['pending'])

    def test_a_ledger_that_cannot_be_updated_never_changes_the_exit_or_the_result(self):
        drive = Drive(self)
        drive.run()
        drive.commit({'docs/r.md': '4'})
        reference = drive.run()
        drive.commit({'docs/r.md': '5'})
        real = ledger.Ledger.settle

        def broken(self, *args, **kwargs):
            raise ledger.LedgerError('disk full')

        with patch.object(ledger.Ledger, 'settle', broken):
            out = drive.run()
        self.assertEqual(out.exit, reference.exit)
        self.assertEqual(out.result['exit_code'], 0)
        self.assertIn('the ledger was not updated', out.stderr)

    def test_a_forced_job_that_cannot_leave_its_marker_is_not_run(self):
        drive = Drive(self)
        with patch.object(ledger.Ledger, '_write', side_effect=ledger.LedgerError('disk full')):
            out = drive.run()
        self.assertEqual((out.exit, out.requests, out.result), (3, [], None))
        self.assertIn('a forced job is not run without its ledger marker', out.stderr)

    def test_the_result_is_written_before_any_ledger_work_for_the_end_of_the_job(self):
        drive = Drive(self)
        seen = {}
        real = ledger.Ledger.settle

        def spy(self, *args, **kwargs):
            seen['result_exists'] = (drive.root / 'result.json').exists()
            return real(self, *args, **kwargs)

        with patch.object(ledger.Ledger, 'settle', spy):
            drive.run()
        self.assertTrue(seen['result_exists'])


class SwitchOff(unittest.TestCase):
    """Level 1: a cache project's job run as if its [cache] table were absent."""

    def check(self, out, drive):
        self.assertEqual(out.exit, 0)
        self.assertNotIn('cache', out.last['config'])
        self.assertNotIn('force', out.last)
        self.assertNotIn('schema', out.expected)
        self.assertNotIn('force', out.expected)
        self.assertEqual(out.result['schema'], 3)
        self.assertNotIn('forced:', out.stderr)
        self.assertNotIn('cache: carry', out.stderr)
        self.assertFalse((drive.state / 'ledger').exists())

    def test_the_flag(self):
        drive = Drive(self)
        self.check(drive.run(no_cache=True), drive)

    def test_the_environment_switch_only_when_it_says_off(self):
        drive = Drive(self)
        self.check(drive.run(env={'DESKTOP_CI_CACHE': 'off'}), drive)
        for value in ('on', 'OFF', '0', '', 'no'):
            with self.subTest(value=value):
                other = Drive(self)
                out = other.run(env={'DESKTOP_CI_CACHE': value})
                self.assertIn('cache', out.last['config'])
                self.assertEqual(out.result['schema'], 4)

    def test_the_schema_3_receipt_of_a_cache_commit_still_verifies(self):
        drive = Drive(self)
        out = drive.run(no_cache=True)
        code, cause, message, extra = receipt.verify(['--receipt', str(drive.root / 'result.json'), '--require', str(drive.required),
                                                      '--project', 'mindhive', '--commit', drive.commits[-1], '--repo', str(drive.repo)])
        self.assertEqual((code, cause), (0, None), message)

    def test_a_switched_off_job_leaves_store_and_ledger_consistent(self):
        drive = Drive(self)
        drive.run()
        before = (drive.state / 'ledger' / 'mindhive.json').read_bytes()
        drive.commit({'docs/r.md': '6'})
        drive.run(no_cache=True)
        self.assertEqual((drive.state / 'ledger' / 'mindhive.json').read_bytes(), before)

    def test_force_with_the_switch_off_is_refused_as_a_project_without_cache(self):
        out = Drive(self).run(force=True, no_cache=True)
        self.assertEqual(out.exit, 2)
        self.assertIn('--force is for a project that turned the cache on', out.stderr)

    def test_force_is_only_for_checks_and_warm(self):
        out = Drive(self).run(force=True, operation='bisect', require=False)
        self.assertEqual((out.exit, out.requests), (2, []))
        self.assertIn('--force is only for checks or warm', out.stderr)


class CacheWipe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='wipe-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state' / 'desktop-ci'
        self.state.mkdir(parents=True)
        env = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state'), 'DESKTOP_CI_LOCKS': '',
                                      'BATCH_GATE_DESKTOP_LOCK': ''})
        env.start()
        self.addCleanup(env.stop)
        self.led = ledger.Ledger('mindhive', 'i' * 64, self.state)
        self.led.begin('a' * 32, 'b' * 40, True)
        self.order = []
        for name, value in (('settings', lambda: {'host': 'h'}), ('broker', lambda *a: 'b')):
            patcher = patch.object(remote, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def wipe(self, transport):
        def spy(*args, **kwargs):
            self.order.append(('transport', (self.state / 'ledger' / 'mindhive.json').exists()))
            return transport(*args, **kwargs)

        err = io.StringIO()
        with patch.object(remote, 'tailscale', spy), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = remote.cache_wipe(argparse.Namespace(project='mindhive', lock=[]))
        return code, err.getvalue()

    def test_the_ledger_is_gone_before_the_store_is_touched_and_stays_gone_if_the_wipe_fails(self):
        code, err = self.wipe(lambda *a, **k: (0, ['{"removed": 3}']))
        self.assertEqual(code, 0)
        self.assertEqual(self.order, [('transport', False)])
        self.assertIn('the ledger was removed', err)
        self.order.clear()
        self.led.begin('c' * 32, 'd' * 40, True)
        code, _ = self.wipe(lambda *a, **k: (1, []))
        self.assertEqual(code, 3)
        self.assertFalse((self.state / 'ledger' / 'mindhive.json').exists())

    def test_no_ledger_is_fine_and_a_ledger_that_cannot_be_removed_stops_the_wipe(self):
        (self.state / 'ledger' / 'mindhive.json').unlink()
        self.assertEqual(self.wipe(lambda *a, **k: (0, ['{"removed": 0}']))[0], 0)
        self.order.clear()
        self.led.begin('c' * 32, 'd' * 40, True)
        with patch.object(ledger.os, 'unlink', side_effect=PermissionError('x')):
            code, err = self.wipe(lambda *a, **k: (0, ['{"removed": 0}']))
        self.assertEqual((code, self.order), (3, []))  # the store was not touched
        self.assertIn('could not be removed', err)

    def test_a_corrupt_ledger_or_one_for_another_toolchain_is_removed_too(self):
        (self.state / 'ledger' / 'mindhive.json').write_text('garbage')
        self.assertEqual(self.wipe(lambda *a, **k: (0, ['{"removed": 0}']))[0], 0)
        self.assertFalse((self.state / 'ledger' / 'mindhive.json').exists())

    def test_remove_refuses_a_bad_project_name(self):
        for bad in ('../x', 'A', '', 'x' * 65):
            with self.assertRaises(ledger.LedgerError):
                ledger.remove(bad, self.state)


class TwoCallersOneLedger(unittest.TestCase):
    """Argus's poller and `mise run desktop-gate` share a state directory: two real processes, one ledger, no lost update."""

    SCRIPT = textwrap.dedent('''
        import argparse, io, json, sys, time, os
        from pathlib import Path
        from unittest.mock import patch
        from desktop_ci import remote, protocol
        sys.path.insert(0, os.environ['REPO_ROOT'])
        from tests.test_receipt_v4_controller import Drive
        import unittest
        class Case(unittest.TestCase):
            def runTest(self): pass
        case = Case()
        drive = Drive(case, toml=open(os.environ['TOML']).read())
        drive.repo = Path(os.environ['REPO'])
        drive.root = Path(os.environ['ROOT'])
        drive.state = drive.root / 'state' / 'desktop-ci'
        drive.required = drive.root / 'required.json'
        drive.commits = [os.environ['SHA']]
        real = drive.transport
        def slow(*a, **k):
            time.sleep(0.15)  # inside the critical section: the other caller must be waiting on the machine lock
            return real(*a, **k)
        drive.transport = slow
        codes = []
        for _ in range(int(os.environ['N'])):
            drive.requests.clear()
            out = drive.run()
            codes.append(out.exit)
        print(json.dumps(codes))
    ''')

    def test_two_processes_never_lose_a_ledger_update(self):
        drive = Drive(self)
        toml = drive.root / 'cache.toml'
        toml.write_text(CACHE_TOML)
        env = {**os.environ, 'REPO_ROOT': str(harness.ROOT), 'TOML': str(toml), 'REPO': str(drive.repo), 'ROOT': str(drive.root),
               'SHA': drive.commits[-1], 'N': '3', 'PYTHONPATH': str(harness.ROOT), 'DESKTOP_CI_LOCKS': '',
               'BATCH_GATE_DESKTOP_LOCK': ''}
        procs = [subprocess.Popen([sys.executable, '-c', self.SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) for _ in range(2)]
        outputs = [p.communicate(timeout=300) for p in procs]
        for proc, (out, err) in zip(procs, outputs):
            self.assertEqual(proc.returncode, 0, err[-2000:])
            self.assertEqual(json.loads(out.strip().splitlines()[-1]), [0, 0, 0])
        data = drive.ledger_data()
        self.assertEqual(len({g['job_id'] for g in data['history']}), 6)  # six jobs, six distinct greens, none lost
        self.assertIsNone(data['pending'])


class Units(unittest.TestCase):
    def test_green_of_a_census_less_result(self):
        result = {'commit': 'c' * 40, 'tree': 'd' * 40, 'job_id': 'e' * 32, 'cache': 'used',
                  'metrics': {'tests_passed': None, 'report_counts': None}}
        self.assertEqual(cachejob.green_of(result)['report_counts'], {})
        self.assertEqual(cachejob.green_of(result)['tests_passed'], 0)

    def test_a_job_report_says_what_happened(self):
        drive = Drive(self)
        calls = []
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(drive.root / 'state')}):
            report = self.report(drive, calls)
        self.assertEqual((report.exit, report.forced, report.reason, report.outcome), (0, True, 'no ledger', 'unknown'))

    def report(self, drive, calls):
        return cachejob.run(argparse.Namespace(operation='checks', force=False), lambda *a: calls.append(a) or 0,
                              (None, drive.repo, drive.commits[-1], drive.config, {}, {}, 'p', {}, 60, 'mindhive',
                               json.loads(drive.profile_raw), 'r' * 64))


if __name__ == '__main__':
    unittest.main()
