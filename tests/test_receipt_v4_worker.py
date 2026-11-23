"""Receipt v4, step 5: the guest worker.

A cache job's result is schema 4: `cache` says how the Turbo cache served it (`used`, `forced`, `unavailable`) and
`carried` names the test reports a cache hit stood in for. The worker does what the census cannot: it asks the cache
account for the stored evidence of each hit, checks it again with the census's own strictness, adds it to the reports
the job ran, and only then judges the floors. A forced job (`force: true`, sent only by the controller) uses no cache
at all, sets the config's `forced_env`, and replaces what the store holds. A job without a cache profile is the old
worker (tests/test_cache_inert.py and the goldens pin that)."""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

from desktop_ci import config as project_config
from desktop_ci import protocol
from tests import inert_harness as harness
from tests.helpers import ROOT, load_worker, sample_config
from tests.test_cache_wiring import CACHE_POLICY, cache_scenario, fakes, labels, play, steps
from tests.test_cache_promote import green_report

HASH = lambda n: f'{n:016x}'
ORIGIN = {'job_id': 'a' * 32, 'commit': 'b' * 40, 'tree': 'c' * 40, 'finished_at': '2026-11-16T12:00:00Z'}
REQUIRED = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history', 'min_tests_passed': 10,
            'critical_suite_pattern': r'(^|/)ledger/', 'required_reports': {'@s+web#test.json': 4, '@s+db#test:db.json': 3}}


def metrics(counts, **extra):
    return {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': sum(counts.values()), 'tests_failed': 0,
            'tests_pending': 0, 'critical_skipped': 0, 'reports': len(counts), 'report_counts': dict(counts),
            'cache_hits': 3, 'cache_misses': 2, 'failed_tests': [], **extra}


def entry(task, passed=3, origin=None, number=1, **report):
    return {'task': task, 'hash': HASH(number), 'origin': origin or ORIGIN, 'report': report or green_report(passed)}


def worker_for(profile=None):
    worker = load_worker()
    worker.configure_workspace('demo', 'a' * 64, {'turbo': '2.9.12', 'pins': {'node': '24.19.0'}})
    return worker


class MergeCarried(unittest.TestCase):
    """`merge_carried(request, run metrics, hits, restored, repo)` -> (metrics, carried): pure, and the whole judgement."""

    def setUp(self):
        self.worker = worker_for()
        self.request = {'required': copy.deepcopy(REQUIRED)}
        self.hits = [{'task': '@s/db#test:db', 'hash': HASH(2)}]
        self.run = metrics({'@s+web#test.json': 4})
        self.restored = {'entries': [entry('@s/db#test:db', 5, number=2)], 'missing': []}

    def merge(self, **changes):
        args = {'request': self.request, 'metrics': self.run, 'hits': self.hits, 'restored': self.restored, 'repo': '/r/repo'}
        args.update(changes)
        return self.worker.merge_carried(args['request'], args['metrics'], args['hits'], args['restored'], args['repo'])

    def refused(self, pattern, **changes):
        with self.assertRaisesRegex(AssertionError, pattern):
            self.merge(**changes)

    def test_run_and_carried_reports_are_summed_and_the_origin_is_recorded(self):
        got, carried = self.merge()
        self.assertEqual((got['tests_passed'], got['tests_failed'], got['tests_pending'], got['critical_skipped'], got['reports']),
                         (9, 0, 0, 0, 2))
        self.assertEqual(got['report_counts'], {'@s+db#test:db.json': 5, '@s+web#test.json': 4})
        self.assertEqual(carried, {'@s+db#test:db.json': {'hash': HASH(2), 'origin_job': 'a' * 32, 'origin_commit': 'b' * 40}})

    def test_everything_but_the_report_numbers_is_the_runs(self):
        got, _ = self.merge()
        for key in ('lint_s', 'typecheck_s', 'test_s', 'cache_hits', 'cache_misses', 'failed_tests'):
            self.assertEqual(got[key], self.run[key], key)
        self.assertEqual(self.run['tests_passed'], 4)  # the input is not changed

    def test_the_floors_count_run_and_carried_reports_together(self):
        self.merge()  # @s+db#test:db.json is required at 3: only the carried report (5) can satisfy it
        self.request['required']['required_reports']['@s+db#test:db.json'] = 5
        self.merge()  # exactly at the floor
        self.request['required']['required_reports']['@s+db#test:db.json'] = 6
        self.refused('too few tests')

    def test_a_required_report_that_neither_ran_nor_was_carried_is_missing(self):
        self.refused('required test report is missing', hits=[], restored={'entries': [], 'missing': []})

    def test_with_nothing_carried_it_is_the_old_judgement_over_the_run_reports(self):
        full = metrics({'@s+web#test.json': 4, '@s+db#test:db.json': 3})
        got, carried = self.merge(metrics=full, hits=[], restored={'entries': [], 'missing': []})
        self.assertEqual((carried, got['report_counts']), ({}, full['report_counts']))
        self.refused('no test reports', metrics=metrics({}), hits=[], restored={'entries': [], 'missing': []},
                     request={'required': None})

    def test_without_a_required_profile_carried_reports_still_count_and_nothing_is_required(self):
        got, carried = self.merge(request={'required': None}, metrics=metrics({}))
        self.assertEqual((got['reports'], list(carried)), (1, ['@s+db#test:db.json']))

    def test_a_hit_the_store_could_not_restore_fails_the_job_and_names_the_task(self):
        self.refused('@s/db#test:db', restored={'entries': [], 'missing': [
            {'task': '@s/db#test:db', 'hash': HASH(2), 'reason': 'there is no evidence for this entry'}]})
        self.refused('no evidence', restored={'entries': [], 'missing': [
            {'task': '@s/db#test:db', 'hash': HASH(2), 'reason': 'there is no evidence for this entry'}]})

    def test_what_comes_back_must_be_exactly_what_was_asked_for(self):
        for label, restored in {
            'a different hash': {'entries': [entry('@s/db#test:db', 5, number=3)], 'missing': []},
            'a different task': {'entries': [entry('@s/other#test', 5, number=2)], 'missing': []},
            'an extra entry': {'entries': [entry('@s/db#test:db', 5, number=2), entry('@s/web#test', 4, number=9)], 'missing': []},
            'no entry': {'entries': [], 'missing': []},
            'a repeated entry': {'entries': [entry('@s/db#test:db', 5, number=2)] * 2, 'missing': []},
        }.items():
            with self.subTest(label):
                self.refused('restore', restored=restored)

    def test_a_restored_answer_with_the_wrong_shape_is_refused(self):
        for restored in (None, [], {}, {'entries': []}, {'entries': 'x', 'missing': []}, {'entries': [], 'missing': 'x'},
                         {'entries': [5], 'missing': []}, {'entries': [{'task': '@s/db#test:db'}], 'missing': []},
                         {'entries': [{**entry('@s/db#test:db', 5, number=2), 'extra': 1}], 'missing': []}):
            with self.subTest(restored=str(restored)[:50]):
                self.refused('restore', restored=restored)

    def test_a_carried_report_is_judged_again_as_strictly_as_one_the_job_ran(self):
        tamper = {
            'counters disagree': {**green_report(5), 'numPassedTests': 6},
            'a failed test': {**green_report(5), 'numFailedTests': 1, 'success': False},
            'success false': {**green_report(5), 'success': False},
            'failed suite': {**green_report(5), 'numFailedTestSuites': 1},
            'unknown status': {**green_report(5), 'testResults': [{'name': '/x.test.ts', 'status': 'passed',
                                                                   'assertionResults': [{'status': 'weird'}] * 5}]},
            'not an object': [],
        }
        for label, report in tamper.items():
            with self.subTest(label):
                self.refused('carried|tests|report', restored={'entries': [{**entry('@s/db#test:db', 5, number=2), 'report': report}],
                                                               'missing': []})

    def test_a_carried_report_with_a_pending_record_is_refused(self):
        report = green_report(5)
        report['testResults'][0]['assertionResults'].append({'status': 'pending'})
        report['numTotalTests'] = 6
        self.refused('never ran|tests|carried', restored={'entries': [{**entry('@s/db#test:db', 5, number=2), 'report': report}],
                                                          'missing': []})

    def test_skipped_tests_in_a_critical_suite_are_counted_with_the_current_pattern(self):
        report = green_report(5)
        report['testResults'][0]['name'] = '/r/repo/packages/x/ledger/a.test.ts'
        report['testResults'][0]['assertionResults'].append({'status': 'skipped'})
        report['numTotalTests'], report['numPendingTests'] = 6, 1
        got, _ = self.merge(restored={'entries': [{**entry('@s/db#test:db', 5, number=2), 'report': report}], 'missing': []})
        self.assertEqual((got['critical_skipped'], got['tests_pending']), (1, 1))
        self.request['required']['critical_suite_pattern'] = r'(^|/)other/'  # a pattern changed since the entry was made
        got, _ = self.merge()
        self.assertEqual(got['critical_skipped'], 0)

    def test_a_carried_report_may_not_also_be_a_run_report(self):
        self.refused('both run and carried', metrics=metrics({'@s+web#test.json': 4, '@s+db#test:db.json': 3}))

    def test_at_most_64_reports_in_all(self):
        counts = {f'r{i}.json': 1 for i in range(63)}
        self.merge(metrics=metrics(counts), request={'required': None})
        counts['r63.json'] = 1
        self.refused('64', metrics=metrics(counts), request={'required': None})

    def test_the_origin_comes_from_the_evidence_and_must_be_well_formed(self):
        for origin in ({**ORIGIN, 'job_id': 'x'}, {**ORIGIN, 'commit': 'B' * 40}, {**ORIGIN, 'commit': 7}, {}, None):
            with self.subTest(origin=origin):
                self.refused('restore|carried|origin',
                             restored={'entries': [{**entry('@s/db#test:db', 5, number=2), 'origin': origin}], 'missing': []})

    def test_the_hits_asked_for_are_validated_too(self):
        for hits in ([{'task': '@s/db#test:db'}], [{'task': 'a b', 'hash': HASH(2)}], [{'task': '@s/db#test:db', 'hash': 'zz'}],
                     [{'task': '@s/db#build', 'hash': HASH(2)}], 'x', [{'task': '@s/db#test:db', 'hash': HASH(2), 'x': 1}]):
            with self.subTest(hits=str(hits)[:40]):
                self.refused('carr|hit|restore', hits=hits)

    def test_one_task_cannot_be_named_twice(self):
        twice = [{'task': '@s/db#test:db', 'hash': HASH(2)}, {'task': '@s/db#test:db', 'hash': HASH(3)}]
        self.refused('carr', hits=twice)

    def test_the_worst_case_result_still_fits_the_result_size_limit(self):
        names = {f'@scope+package-with-a-long-name-{i:02d}#test:db.json': 1 for i in range(64)}
        hits = [{'task': n[:-5].replace('+', '/'), 'hash': HASH(i)} for i, n in enumerate(names)]
        restored = {'entries': [{'task': h['task'], 'hash': h['hash'], 'origin': ORIGIN, 'report': green_report(1)} for h in hits],
                    'missing': []}
        got, carried = self.merge(metrics=metrics({}), hits=hits, restored=restored, request={'required': None})
        self.assertEqual(len(carried), 64)
        result = {'schema': 4, 'status': 'complete', 'project': 'demo', 'required_sha256': 'f' * 64, 'job_id': 'a' * 32,
                  'nonce': 'b' * 64, 'commit': 'c' * 40, 'tree': 'd' * 40, 'lock_sha256': 'e' * 64,
                  'profile_sha256': 'f' * 64, 'operation': 'checks', 'runner_id': '12345678-1234-1234-1234-123456789abc',
                  'exit_code': 0, 'duration_ms': 1, 'steps': [{'name': f'step-{i}', 'exit_code': 0, 'duration_ms': 1} for i in range(16)],
                  'failed_tasks': [], 'metrics': got, 'cache': 'used', 'carried': carried}
        self.assertLess(len(self.worker.serialized(result).encode()), self.worker.RESULT_LIMIT)
        protocol.validate_shape(result, schema=4)


class RunCensusCarry(unittest.TestCase):
    def setUp(self):
        self.worker = worker_for()

    def ask(self, answer, carry, returncode=0):
        done = subprocess.CompletedProcess([], returncode, stdout=json.dumps(answer).encode())
        with patch.object(self.worker, 'as_user', lambda *a, **k: done):
            return self.worker.run_census({'operation': 'checks', 'required': None}, {'commit': 'c' * 40}, True, carry=carry)

    def good(self, **extra):
        return {'metrics': metrics({'a.json': 1}), 'failed_tasks': [], **extra}

    def test_without_carry_the_answer_and_the_return_are_the_old_ones(self):
        got = self.ask(self.good(), False)
        self.assertEqual(len(got), 2)
        with self.assertRaises(AssertionError):
            self.ask(self.good(carry={'hits': []}), False)

    def test_with_carry_the_hits_come_back_as_a_third_value(self):
        hits = [{'task': '@s/web#test', 'hash': HASH(1)}]
        got = self.ask(self.good(carry={'hits': hits}), True)
        self.assertEqual((len(got), got[2]), (3, hits))

    def test_with_carry_a_missing_or_malformed_carry_answer_is_refused(self):
        for carry in (None, [], {}, {'hits': 'x'}, {'hits': [5]}, {'hits': [{'task': 'a b', 'hash': HASH(1)}]},
                      {'hits': [{'task': '@s/web#test', 'hash': 'zz'}]}, {'hits': [{'task': '@s/web#build', 'hash': HASH(1)}]},
                      {'hits': [{'task': f'@s/p{i}#test', 'hash': HASH(i)} for i in range(65)]}, {'hits': [], 'x': 1}):
            answer = self.good() if carry is None else self.good(carry=carry)
            with self.subTest(carry=str(carry)[:40]), self.assertRaises(AssertionError):
                self.ask(answer, True)

    def test_the_request_to_the_census_has_carry_only_when_asked(self):
        seen = []

        def capture(command, env, cwd, timeout, **kwargs):
            asked = json.loads(command[-1])
            seen.append(asked)
            answer = self.good(carry={'hits': []}) if 'carry' in asked else self.good()
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(answer).encode())

        with patch.object(self.worker, 'as_user', capture):
            self.worker.run_census({'operation': 'checks', 'required': None}, {'commit': 'c' * 40}, True, carry=True)
            self.worker.run_census({'operation': 'checks', 'required': None}, {'commit': 'c' * 40}, True)
        self.assertEqual(seen[0].get('carry'), True)
        self.assertNotIn('carry', seen[1])


class RestoreCarried(unittest.TestCase):
    def setUp(self):
        self.worker = worker_for()
        self.worker.CACHE_HOME = __import__('pathlib').Path('/var/lib/desktop-ci/cache/demo')
        self.worker.CACHE_PROFILE = 'a1b2c3d4e5f60718'
        self.calls = []

    def run_restore(self, stdout=b'{"entries": [], "missing": []}', returncode=0, hits=None):
        def as_cache(command, timeout, stdin=None):
            self.calls.append((command, timeout, stdin))
            return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=b'')

        with patch.object(self.worker, 'as_cache', as_cache):
            return self.worker.restore_carried(hits if hits is not None else [{'task': '@s/web#test', 'hash': HASH(1)}])

    def test_it_runs_the_restore_mode_as_the_cache_account_with_the_wanted_tasks_only(self):
        self.run_restore()
        command, timeout, _ = self.calls[0]
        self.assertEqual(command[:3], [self.worker.PYTHON, '-I', '-B'])
        self.assertEqual((command[3], command[5]), ('-c', 'restore'))
        spec = json.loads(command[6])
        self.assertEqual(spec, {'store': '/var/lib/desktop-ci/cache/demo', 'profile': 'a1b2c3d4e5f60718',
                                'wanted': [['@s/web#test', HASH(1)]]})
        self.assertLessEqual(timeout, 300)

    def test_the_answer_is_returned_as_data(self):
        got = self.run_restore(json.dumps({'entries': [entry('@s/web#test', 3)], 'missing': []}).encode())
        self.assertEqual(got['entries'][0]['task'], '@s/web#test')

    def test_a_restore_that_fails_or_prints_rubbish_fails_closed(self):
        for stdout, code in ((b'', 1), (b'not json', 0), (b'[]', 0), (b'{"entries": 1}', 0), (b'{"entries": [], "missing": []}', 1)):
            with self.subTest(stdout=stdout, code=code), self.assertRaises(AssertionError):
                self.run_restore(stdout, code)

    def test_a_timeout_is_a_failure_not_a_skip(self):
        def slow(command, timeout, stdin=None):
            raise subprocess.TimeoutExpired(command, timeout)

        with patch.object(self.worker, 'as_cache', slow), self.assertRaises(AssertionError):
            self.worker.restore_carried([{'task': '@s/web#test', 'hash': HASH(1)}])


def cache_scenario_v4(**overrides):
    scenario = cache_scenario(**overrides)
    scenario.setdefault('required', copy.deepcopy(REQUIRED))
    return scenario


def carry_patches(hits, restored=None, counts=None, server=True, seen=None):
    """Fakes for the census and the restore: the job ran @s/web#test and the cache served the hits."""
    counts = counts or {'@s+web#test.json': 4}
    answer = {'entries': [entry(h['task'], 5, number=int(h['hash'], 16)) for h in hits], 'missing': []} if restored is None else restored

    def census(request, state, green, carry=False):
        if seen is not None:
            seen.append(('census', green, carry))
        base = metrics(counts)
        return (base, [], list(hits)) if carry else (base, [])

    def restore(found):
        if seen is not None:
            seen.append(('restore', found))
        return answer

    return {**fakes(server=server), 'run_census': census, 'restore_carried': restore}


class SchemaFourResult(unittest.TestCase):
    def result(self, trace):
        return json.loads(trace['results'][0])

    def test_a_cache_job_that_carried_reports_says_so(self):
        hits = [{'task': '@s/db#test:db', 'hash': HASH(2)}]
        seen = []
        trace = play(cache_scenario_v4(), carry_patches(hits, seen=seen))
        result = self.result(trace)
        self.assertEqual((result['schema'], result['cache']), (4, 'used'))
        self.assertEqual(result['carried'], {'@s+db#test:db.json': {'hash': HASH(2), 'origin_job': 'a' * 32, 'origin_commit': 'b' * 40}})
        self.assertEqual(result['metrics']['report_counts'], {'@s+db#test:db.json': 5, '@s+web#test.json': 4})
        self.assertEqual(result['metrics']['tests_passed'], 9)
        self.assertEqual([s for s in seen if s[0] == 'census'], [('census', True, True)])
        self.assertEqual([s[1] for s in seen if s[0] == 'restore'], [hits])
        protocol.validate_shape(result, schema=4)

    def test_nothing_to_restore_means_no_restore_is_run(self):
        seen = []
        result = self.result(play(cache_scenario_v4(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}, seen=seen)))
        self.assertEqual((result['schema'], result['cache'], result['carried']), (4, 'used', {}))
        self.assertEqual([s for s in seen if s[0] == 'restore'], [])

    def test_a_hit_that_cannot_be_restored_fails_the_job_it_is_never_a_silent_pass(self):
        hits = [{'task': '@s/db#test:db', 'hash': HASH(2)}]
        patches = carry_patches(hits, restored={'entries': [], 'missing': [{'task': '@s/db#test:db', 'hash': HASH(2), 'reason': 'x'}]})
        with self.assertRaisesRegex(AssertionError, '@s/db#test:db'):
            play(cache_scenario_v4(), patches)

    def test_a_server_that_did_not_start_is_unavailable_and_carries_nothing(self):
        seen = []
        result = self.result(play(cache_scenario_v4(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3},
                                                                      server=False, seen=seen)))
        self.assertEqual((result['schema'], result['cache'], result['carried']), (4, 'unavailable', {}))
        self.assertEqual([s for s in seen if s[0] == 'census'], [('census', True, False)])  # no carry: nothing could have been served

    def test_a_red_cache_job_is_schema_4_with_nothing_carried_and_no_carry_request(self):
        seen = []
        trace = play(cache_scenario_v4(exit_code=1), carry_patches([], seen=seen))
        result = self.result(trace)
        self.assertEqual((result['schema'], result['cache'], result['carried'], result['exit_code']), (4, 'used', {}, 1))
        self.assertEqual([s for s in seen if s[0] == 'census'], [('census', False, False)])

    def test_the_other_operations_of_a_cache_job_are_schema_4_too(self):
        bisect = self.result(play(cache_scenario_v4(operation='bisect'), carry_patches([])))
        self.assertEqual((bisect['schema'], bisect['cache'], bisect['carried']), (4, 'used', {}))
        warm = self.result(play(cache_scenario_v4(operation='warm'), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3})))
        self.assertEqual((warm['schema'], warm['cache']), (4, 'used'))

    def test_a_job_that_failed_before_the_inside_phase_still_says_how_the_cache_was_meant_to_serve_it(self):
        worker = worker_for()
        worker.configure_workspace('demo', 'a' * 64, {'turbo': '2.9.12', 'pins': {'node': '24.19.0'}})
        request = {'nonce': 'n' * 64, 'required_sha256': None, 'profile_sha256': 'p' * 64, 'operation': 'checks', 'runner_id': 'r'}
        manifest = {'commit': 'c' * 40, 'tree': 'd' * 40, 'lock_sha256': 'l' * 64}
        state = {'steps': [], 'exit_code': 1, 'failed_tasks': [], 'metrics': None}
        config = {'project': 'demo'}
        from pathlib import Path
        root = Path('/x' + 'a' * 32)
        for force, expected in ((True, 'forced'), (False, 'unavailable')):
            result = worker.build_result(root, {**request, **({'force': True} if force else {})}, config, manifest, dict(state), 1.0)
            self.assertEqual((result['schema'], result['cache'], result['carried']), (4, expected, {}))

    def test_a_job_without_a_cache_profile_is_the_old_schema_3_result(self):
        with_cache = self.result(play(cache_scenario_v4(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3})))
        import tempfile
        with tempfile.TemporaryDirectory(prefix='desktop-plain-') as scratch:
            plain = json.loads(harness.run_job(ROOT / 'desktop_ci' / 'guest' / 'worker.py', harness.scenarios()['preflight-census-green'],
                                               scratch, name='plain_v4')['results'][0])
        self.assertEqual(plain['schema'], 3)
        self.assertEqual(set(with_cache) - set(plain), {'cache', 'carried'})
        self.assertNotIn('cache', plain)

    def test_a_cache_job_with_no_census_carries_nothing_and_asks_for_none(self):
        scenario = cache_scenario_v4()
        scenario['required'] = None
        scenario['config'] = sample_config(cache={'turbo': '2.9.12'}, checks={'census': 'none', 'phase': [{'name': 'verify', 'task': 'verify'}]})
        seen = []
        result = self.result(play(scenario, carry_patches([], seen=seen)))
        self.assertEqual((result['schema'], result['cache'], result['carried']), (4, 'used', {}))
        self.assertEqual([s for s in seen if s[0] == 'census'], [])


class ForcedJobs(unittest.TestCase):
    def forced(self, **overrides):
        scenario = cache_scenario_v4(**overrides)
        scenario['force'] = True
        scenario['config'] = sample_config(cache={'turbo': '2.9.12', 'forced_env': {'GATE_TEST_FULL': '1'}})
        return scenario

    def test_a_forced_job_starts_no_cache_server_and_has_no_bridge_or_remote(self):
        trace = play(self.forced(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}))
        self.assertNotIn('start_cache_server', labels(trace))
        self.assertNotIn('stop_cache_server', labels(trace))
        self.assertNotIn('cache', json.loads(trace['files']['runtime.json']))
        bridge = [event for event in trace['events'] if event[0] == 'bridges-outside'][0][1]
        self.assertFalse([b for b in bridge if b[0] == str(project_config.CACHE_PORT)])
        for event in steps(trace):
            self.assertEqual(event[3]['TURBO_CACHE'], 'local:rw', event[1])
            self.assertFalse({'TURBO_API', 'TURBO_TEAM', 'TURBO_TOKEN'} & set(event[3]), event[1])

    def test_the_forced_env_is_set_for_the_inside_phase_only(self):
        trace = play(self.forced(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}))
        for event in steps(trace):
            name, env, inside = event[1], event[3], event[7]
            if inside and name == 'application-checks':
                self.assertEqual(env['GATE_TEST_FULL'], '1')
            elif not inside:
                self.assertNotIn('GATE_TEST_FULL', env, name)

    def test_nightly_env_reaches_only_the_application_checks_of_a_nightly_job(self):
        def checks_env(scenario):
            trace = play(scenario, carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}))
            return {event[1]: event[3] for event in steps(trace) if event[1] == 'application-checks' or not event[7]}
        scenario = self.forced()
        scenario['config'] = sample_config(cache={'turbo': '2.9.12', 'forced_env': {'GATE_TEST_FULL': '1'},
                                                  'nightly_env': {'PREFLIGHT_TYPECHECK_TSC': '1'}})
        plain = checks_env(scenario)
        self.assertEqual(plain['application-checks']['GATE_TEST_FULL'], '1')
        self.assertNotIn('PREFLIGHT_TYPECHECK_TSC', {name for env in plain.values() for name in env})
        night = checks_env({**scenario, 'nightly': True})
        self.assertEqual((night['application-checks']['GATE_TEST_FULL'], night['application-checks']['PREFLIGHT_TYPECHECK_TSC']), ('1', '1'))
        self.assertNotIn('PREFLIGHT_TYPECHECK_TSC', {name for step, env in night.items() if step != 'application-checks' for name in env})

    def test_the_result_says_forced_carries_nothing_and_asks_the_census_for_no_carry(self):
        seen = []
        trace = play(self.forced(), carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}, seen=seen))
        result = json.loads(trace['results'][0])
        self.assertEqual((result['schema'], result['cache'], result['carried']), (4, 'forced', {}))
        self.assertEqual([s for s in seen if s[0] == 'census'], [('census', True, False)])
        protocol.validate_shape(result, schema=4)

    def test_a_forced_red_job_still_says_forced(self):
        result = json.loads(play(self.forced(exit_code=1), carry_patches([]))['results'][0])
        self.assertEqual((result['cache'], result['carried'], result['exit_code']), ('forced', {}, 1))

    def test_a_forced_green_job_promotes_with_replace_and_a_normal_one_without(self):
        calls = []
        record = harness.Timeline(lambda events: (lambda *a, **k: calls.append((a[1:], k)) or True))
        play(self.forced(), {**carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}), 'promote_green_job': record})
        self.assertEqual([k for _, k in calls], [{'replace': True}])
        calls.clear()
        play(cache_scenario_v4(), {**carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}), 'promote_green_job': record})
        self.assertEqual([k for _, k in calls], [{}])

    def test_nightly_needs_force_and_a_cache_profile_and_must_be_exactly_true(self):
        worker = worker_for()
        config = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]}})
        with_cache = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]},
                                              'cache': {'turbo': '2.9.12'}})
        base = {'project': 'demo', 'required': None, 'required_sha256': None, 'operation': 'checks'}
        worker.check_request_binding({**base, 'force': True, 'nightly': True}, with_cache)
        for request, conf in (({**base, 'nightly': True}, with_cache), ({**base, 'force': True, 'nightly': True}, config),
                              ({**base, 'force': False, 'nightly': True}, with_cache), ({**base, 'force': True, 'nightly': False}, with_cache),
                              ({**base, 'force': True, 'nightly': 1}, with_cache), ({**base, 'force': True, 'nightly': None}, with_cache)):
            with self.subTest(request=request), self.assertRaises(AssertionError):
                worker.check_request_binding(request, conf)

    def test_the_request_unit_limits_must_be_the_configs_and_the_result_names_only_those(self):
        worker = worker_for()
        plain = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]}})
        asked = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]},
                                         'limits': {'cpu_percent': 800}})
        base = {'project': 'demo', 'required': None, 'required_sha256': None, 'operation': 'checks'}
        worker.check_request_binding(base, plain)
        worker.check_request_binding({**base, 'unit': {'cpu_percent': 800}}, asked)
        for request, conf in ((base, asked), ({**base, 'unit': {'cpu_percent': 800}}, plain), ({**base, 'unit': {'cpu_percent': 400}}, asked),
                              ({**base, 'unit': {'cpu_percent': 800, 'memory_gb': 16}}, asked)):
            with self.subTest(request=request), self.assertRaises(AssertionError):
                worker.check_request_binding(request, conf)
        state = {'metrics': None, 'exit_code': 0, 'steps': [], 'failed_tasks': []}
        manifest = {'commit': 'c' * 40, 'tree': 'd' * 40, 'lock_sha256': 'e' * 64}
        request = {**base, 'nonce': 'b' * 64, 'required_sha256': None, 'profile_sha256': 'f' * 64, 'runner_id': 'r'}
        root = Path('a' * 32)
        self.assertNotIn('unit', worker.build_result(root, request, plain, manifest, state, 1.0)['metrics'])
        named = worker.build_result(root, {**request, 'unit': {'cpu_percent': 800}}, asked, manifest, state, 1.0)
        self.assertEqual(named['metrics']['unit'], {'cpu_percent': 800})
        self.assertNotIn('unit', state['metrics'] or {})

    def test_force_needs_a_cache_profile_and_must_be_exactly_true(self):
        worker = worker_for()
        config = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]}})
        with_cache = project_config.validate({'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]},
                                              'cache': {'turbo': '2.9.12'}})
        base = {'project': 'demo', 'required': None, 'required_sha256': None, 'operation': 'checks'}
        worker.check_request_binding({**base, 'force': True}, with_cache)
        worker.check_request_binding(base, config)
        for request, conf in (({**base, 'force': True}, config), ({**base, 'force': False}, with_cache),
                              ({**base, 'force': 1}, with_cache), ({**base, 'force': 'true'}, with_cache),
                              ({**base, 'force': None}, with_cache)):
            with self.subTest(force=request['force']), self.assertRaises(AssertionError):
                worker.check_request_binding(request, conf)


class PromoteLine(unittest.TestCase):
    def test_a_promoted_green_cache_job_prints_one_line_with_its_outcome_after_the_result(self):
        for ok in (True, False):
            record = harness.Timeline(lambda events, ok=ok: (lambda *a, **k: ok))
            trace = play(cache_scenario_v4(), {**carry_patches([], counts={'@s+web#test.json': 4, '@s+db#test:db.json': 3}),
                                               'promote_green_job': record})
            lines = [line for line in trace['stdout'] if line.startswith('CI_DESKTOP_')]
            self.assertEqual([line.split(':')[0] for line in lines], ['CI_DESKTOP_RESULT', 'CI_DESKTOP_PROMOTE'])
            self.assertEqual(json.loads(lines[1].split(': ', 1)[1]), {'job_id': harness.JOB, 'ok': ok})

    def test_a_red_job_and_a_job_without_a_cache_print_no_such_line(self):
        red = play(cache_scenario_v4(exit_code=1), carry_patches([]))
        self.assertEqual([l for l in red['stdout'] if l.startswith('CI_DESKTOP_PROMOTE')], [])
        import tempfile
        with tempfile.TemporaryDirectory(prefix='desktop-plain-') as scratch:
            plain = harness.run_job(ROOT / 'desktop_ci' / 'guest' / 'worker.py', harness.scenarios()['preflight-census-green'], scratch,
                                    name='plain_line')
        self.assertEqual([l for l in plain['stdout'] if l.startswith('CI_DESKTOP_PROMOTE')], [])

    def test_the_promote_reports_whether_both_programs_succeeded_and_never_raises(self):
        worker = worker_for()

        class Child:
            def __init__(self, code):
                self.code, self.stdout, self.pid = code, io.BytesIO(), 0

            def wait(self, timeout=None):
                return self.code

            def poll(self):
                return self.code

        import tempfile
        from pathlib import Path
        for codes, expected in (((0, 0), True), ((1, 0), False), ((0, 1), False)):
            made = iter([Child(codes[1]), Child(codes[0])])  # the reader is started first, then the writer
            with tempfile.TemporaryDirectory(prefix='desktop-promote-line-') as scratch, \
                    patch.object(worker.subprocess, 'Popen', lambda *a, **k: next(made)), \
                    patch.object(worker, 'drop_cache', lambda: []), patch.object(worker, 'drop_privileges', lambda network: []), \
                    patch.object(worker, 'cache_code', lambda name: ''):
                root = Path(scratch) / ('f' * 32)
                root.mkdir()
                self.assertIs(worker.promote_green_job(root, {'commit': 'b' * 40, 'tree': 'c' * 40}, __import__('time').monotonic(), 3000), expected)
        with tempfile.TemporaryDirectory(prefix='desktop-promote-line-') as scratch:
            root = Path(scratch) / ('f' * 32)
            root.mkdir()
            self.assertIs(worker.promote_green_job(root, {'commit': 'b' * 40, 'tree': 'c' * 40}, __import__('time').monotonic() - 5000, 3000), False)

    def test_replace_reaches_the_writer_spec_only_when_asked(self):
        worker = worker_for()
        specs = []

        class Child:
            stdout = io.BytesIO()
            pid = 0

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def popen(argv, **kwargs):
            if 'writer' in argv:
                specs.append(json.loads(argv[-1]))
            return Child()

        import tempfile
        from pathlib import Path
        for replace in (False, True):
            with tempfile.TemporaryDirectory(prefix='desktop-promote-spec-') as scratch, \
                    patch.object(worker.subprocess, 'Popen', popen), patch.object(worker, 'drop_cache', lambda: []), \
                    patch.object(worker, 'drop_privileges', lambda network: []), patch.object(worker, 'cache_code', lambda name: ''):
                root = Path(scratch) / ('f' * 32)
                root.mkdir()
                worker.CACHE_HOME = Path('/x')
                worker.CACHE_PROFILE = 'a1b2c3d4e5f60718'
                kwargs = {'replace': True} if replace else {}
                worker.promote_green_job(root, {'commit': 'b' * 40, 'tree': 'c' * 40}, __import__('time').monotonic(), 3000, **kwargs)
        self.assertNotIn('replace', specs[0])
        self.assertIs(specs[1]['replace'], True)


if __name__ == '__main__':
    unittest.main()
