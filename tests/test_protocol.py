"""Data-only result validation: no networking, service calls or wall-clock sleeps."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop_ci import protocol


class ResultProtocolTests(unittest.TestCase):
    def setUp(self):
        self.expected = {'job_id': 'a' * 32, 'nonce': 'b' * 64, 'commit': 'c' * 40,
                         'tree': 'd' * 40, 'lock_sha256': 'e' * 64,
                         'profile_sha256': 'f' * 64, 'operation': 'checks',
                         'runner_id': '12345678-1234-1234-1234-123456789abc',
                         'step_names': ['install', 'setup', 'checks'], 'census_required': True,
                         'project': 'demo', 'required': None, 'required_sha256': None}
        self.result = {key: value for key, value in self.expected.items()
                       if key not in ('step_names', 'census_required', 'required')}
        self.result.update(schema=3, status='complete', exit_code=0, duration_ms=30,
                           steps=[{'name': name, 'exit_code': 0, 'duration_ms': 10}
                                  for name in self.expected['step_names']], failed_tasks=[],
                           metrics={'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 5,
                                    'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0,
                                    'reports': 1, 'report_counts': {'web.json': 5},
                                    'cache_hits': None, 'cache_misses': None, 'failed_tests': []})

    def validate(self, result=None, transport_exit=0):
        return protocol.validate_result(json.dumps(self.result if result is None else result).encode(),
                                        self.expected, transport_exit)

    def test_complete_green_is_accepted(self):
        self.assertEqual(self.validate(), self.result)

    def test_completed_red_prefix_remains_red(self):
        self.result.update(exit_code=42, steps=self.result['steps'][:2], failed_tasks=['@second-brain/web#test'])
        self.result['steps'][-1]['exit_code'] = 42
        self.assertEqual(self.validate()['exit_code'], 42)

    def test_every_stale_identity_is_rejected(self):
        replacements = {'job_id': '0' * 32, 'nonce': '0' * 64, 'commit': '0' * 40,
                        'tree': '0' * 40, 'lock_sha256': '0' * 64, 'profile_sha256': '0' * 64,
                        'operation': 'warm', 'runner_id': '00000000-0000-0000-0000-000000000000'}
        for name, value in replacements.items():
            with self.subTest(field=name):
                changed = copy.deepcopy(self.result); changed[name] = value
                with self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_nonzero_transport_never_accepts_green_payload(self):
        for status in (1, 75, 124, 255, -15, False):
            with self.subTest(status=status), self.assertRaises(protocol.ResultError):
                self.validate(transport_exit=status)

    def test_empty_oversized_malformed_and_duplicate_json_are_rejected(self):
        candidates = [b'', b'x' * (protocol.MAX_RESULT_BYTES + 1), b'not-json', b'[]',
                      b'\xff', b'{"schema":1,"schema":1}', b'{"duration_ms":NaN}',
                      b'[' * 1200 + b']' * 1200]
        for raw in candidates:
            with self.subTest(size=len(raw)), self.assertRaises(protocol.ResultError):
                protocol.validate_result(raw, self.expected, 0)

    def test_unknown_artifact_or_ledger_fields_are_rejected(self):
        for key in ('artifact_path', 'gate_row', 'candidate', 'cache_archive'):
            changed = copy.deepcopy(self.result); changed[key] = '/untrusted/path'
            with self.subTest(key=key), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_no_required_field_can_be_omitted(self):
        for name in self.result:
            changed = copy.deepcopy(self.result); del changed[name]
            with self.subTest(name=name), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_green_cannot_omit_checks_or_hide_failed_tasks(self):
        changes = [{'steps': self.result['steps'][:2]}, {'steps': []},
                   {'failed_tasks': ['//#test:scripts']}, {'status': 'running'}]
        for change in changes:
            changed = copy.deepcopy(self.result); changed.update(change)
            with self.subTest(change=change), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_wrong_step_order_duplicate_and_unexpected_steps_are_rejected(self):
        for name in ('setup', 'extra-step', 'install;echo injected'):
            changed = copy.deepcopy(self.result); changed['steps'][0]['name'] = name
            with self.subTest(name=name), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_bad_integer_types_and_limits_are_rejected(self):
        for key in ('schema', 'exit_code', 'duration_ms'):
            for value in (True, 0.0, '0', -1, 9999999999):
                changed = copy.deepcopy(self.result); changed[key] = value
                with self.subTest(key=key, value=value), self.assertRaises(protocol.ResultError):
                    self.validate(changed)

    def test_failed_step_is_never_green_and_red_status_must_match(self):
        self.result['steps'][-1]['exit_code'] = 9
        with self.assertRaises(protocol.ResultError): self.validate()
        self.result['exit_code'] = 8
        with self.assertRaises(protocol.ResultError): self.validate()

    def test_continuation_after_fail_fast_failure_is_rejected(self):
        self.result['steps'][0]['exit_code'] = 9
        self.result['steps'][-1]['exit_code'] = 9
        self.result['exit_code'] = 9
        with self.assertRaises(protocol.ResultError): self.validate()

    def test_malformed_or_duplicate_failed_task_ids_are_rejected(self):
        self.result['exit_code'] = 1
        self.result['steps'][-1]['exit_code'] = 1
        for failed in (['a', 'a'], ['$(execute)'], ['x\ny'], [False], 'not-list', ['x'] * 129):
            self.result['failed_tasks'] = failed
            with self.subTest(failed=failed), self.assertRaises(protocol.ResultError): self.validate()

    def test_invalid_controller_expectations_fail_closed(self):
        for change in ({'step_names': []}, {'step_names': ['checks', 'checks']},
                       {'step_names': ['bad;command']}, {'nonce': 'not-a-nonce'}):
            expected = {**self.expected, **change}
            with self.subTest(change=change), self.assertRaises(protocol.ResultError):
                protocol.validate_result(json.dumps(self.result).encode(), expected, 0)

    def test_green_full_checks_need_a_positive_failure_free_census(self):
        for change in ({'tests_passed': 0}, {'tests_failed': 1}, {'critical_skipped': 1},
                       {'reports': 0}, {'test_s': None}, {'lint_s': None},
                       {'failed_tests': ['x :: y']}):
            changed = copy.deepcopy(self.result); changed['metrics'].update(change)
            with self.subTest(change=change), self.assertRaises(protocol.ResultError):
                self.validate(changed)

    def test_a_project_without_a_census_is_judged_on_step_exits_alone(self):
        self.expected['census_required'] = False
        self.result['metrics'].update({name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS})
        self.assertEqual(self.validate()['exit_code'], 0)
        self.expected['census_required'] = 'yes'
        with self.assertRaises(protocol.ResultError):
            self.validate()

    REQUIRED = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
                'min_tests_passed': 5, 'critical_suite_pattern': None,
                'required_reports': {'web.json': 1, 'db.json': 0}}

    def require(self):
        self.expected.update(required=self.REQUIRED, required_sha256='9' * 64)
        self.result.update(required_sha256='9' * 64)
        self.result['metrics'].update(tests_passed=6, reports=2, report_counts={'web.json': 6, 'db.json': 0})

    def test_a_required_profile_is_met_by_a_complete_manifest(self):
        self.require()
        self.assertEqual(self.validate()['metrics']['reports'], 2)

    def test_a_required_profile_rejects_a_receipt_that_lacks_its_evidence(self):
        self.require()
        cases = {'a required report is missing': {'report_counts': {'web.json': 6}, 'reports': 1, 'tests_passed': 6},
                 'a required report ran too few tests': {'report_counts': {'web.json': 0, 'db.json': 6}},
                 'below the minimum test count': {'report_counts': {'web.json': 2, 'db.json': 2}, 'tests_passed': 4},
                 'no manifest at all': {'report_counts': None},
                 'manifest disagrees with the total': {'tests_passed': 7},
                 'manifest disagrees with the report count': {'reports': 3},
                 'no phase timing': {'lint_s': None}}
        for name, change in cases.items():
            changed = copy.deepcopy(self.result); changed['metrics'].update(change)
            with self.subTest(case=name), self.assertRaises(protocol.ResultError):
                self.validate(changed)

    def test_a_receipt_must_echo_the_callers_project_and_profile(self):
        self.require()
        for change in ({'required_sha256': '8' * 64}, {'required_sha256': None}, {'project': 'other'}):
            changed = copy.deepcopy(self.result); changed.update(change)
            with self.subTest(change=change), self.assertRaises(protocol.ResultError):
                self.validate(changed)

    def test_a_required_profile_applies_even_when_the_config_wants_no_census(self):
        self.require()
        self.expected['census_required'] = False  # what a commit's own `census = "none"` would ask for
        changed = copy.deepcopy(self.result)
        changed['metrics'].update(tests_passed=0, reports=0, report_counts={})
        with self.assertRaises(protocol.ResultError):
            self.validate(changed)

    def test_required_profile_and_its_hash_come_together(self):
        for change in ({'required': self.REQUIRED}, {'required_sha256': '9' * 64}, {'project': 'Bad Name'}):
            with self.subTest(change=change), self.assertRaises(protocol.ResultError):
                protocol.validate_result(json.dumps(self.result).encode(), {**self.expected, **change}, 0)

    def test_report_counts_are_bounded_and_named_safely(self):
        for counts in ({'../x.json': 1}, {'web.json': -1}, {'web.json': True}, {f'r{n}.json': 1 for n in range(65)}, [1]):
            changed = copy.deepcopy(self.result); changed['metrics']['report_counts'] = counts
            with self.subTest(counts=str(counts)[:40]), self.assertRaises(protocol.ResultError):
                self.validate(changed)

    def test_bisect_task_runs_need_no_suite_census(self):
        self.expected['operation'] = self.result['operation'] = 'bisect'
        self.result['metrics'].update({name: None for name in protocol.PHASE_FIELDS + protocol.COUNT_FIELDS})
        self.assertEqual(self.validate()['exit_code'], 0)

    def test_red_reports_bounded_printable_failed_tests(self):
        self.result.update(exit_code=1, failed_tasks=['@second-brain/web#test'])
        self.result['steps'][-1]['exit_code'] = 1
        self.result['metrics'].update(tests_failed=1, failed_tests=['@second-brain/web#test :: a.test.ts :: works'])
        self.assertEqual(self.validate()['metrics']['tests_failed'], 1)
        for failed in (['x' * 301], ['line\nbreak'], [''], ['x'] * 51, 'not-list', [3]):
            changed = copy.deepcopy(self.result); changed['metrics']['failed_tests'] = failed
            with self.subTest(failed=failed), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_metric_fields_are_exact_and_bounded(self):
        for change in ({'extra': 1}, {'tests_passed': -1}, {'tests_passed': True}, {'test_s': 99999999}):
            changed = copy.deepcopy(self.result); changed['metrics'].update(change)
            with self.subTest(change=change), self.assertRaises(protocol.ResultError): self.validate(changed)
        changed = copy.deepcopy(self.result); del changed['metrics']['reports']
        with self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_task_times_are_optional_and_bounded(self):
        times = [{'task': '@x/web#test', 'cache': 'MISS', 'seconds': 500, 'exit_code': 0},
                 {'task': '//#test:scripts', 'cache': 'HIT', 'seconds': 0, 'exit_code': None}]
        self.assertEqual(self.validate()['metrics'].get('task_times'), None)  # absent stays valid
        self.result['metrics']['task_times'] = times
        self.assertEqual(self.validate()['metrics']['task_times'], times)
        self.result['metrics']['task_times'] = [{'task': f'p#t{i}', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0}
                                                for i in range(protocol.MAX_TASK_TIMES)]
        self.assertEqual(len(self.validate()['metrics']['task_times']), protocol.MAX_TASK_TIMES)
        for bad in (None, {}, times[:1] * 2, [{**times[0], 'cache': 'hit'}], [{**times[0], 'seconds': True}],
                    [{**times[0], 'seconds': protocol.MAX_DURATION_MS}], [{**times[0], 'extra': 1}],
                    [{'task': 'p#t', 'cache': 'MISS', 'seconds': 1}], [{**times[0], 'task': 'a b'}],
                    [{**times[0], 'task': 'x' * 161}], ['p#t'],
                    [{'task': f'p#t{i}', 'cache': 'MISS', 'seconds': 1, 'exit_code': 0}
                     for i in range(protocol.MAX_TASK_TIMES + 1)]):
            changed = copy.deepcopy(self.result); changed['metrics']['task_times'] = bad
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(protocol.ResultError): self.validate(changed)

    def test_the_unit_metric_is_exactly_what_the_job_asked_for_or_absent(self):
        unit = {'cpu_percent': 800, 'memory_gb': 14}
        self.assertNotIn('unit', self.validate()['metrics'])
        self.expected['unit'] = unit
        self.result['metrics']['unit'] = dict(unit)
        self.assertEqual(self.validate()['metrics']['unit'], unit)
        for echoed in (None, {'cpu_percent': 400, 'memory_gb': 14}, {'cpu_percent': 800}, {}, 800):
            changed = copy.deepcopy(self.result)
            if echoed is None:
                del changed['metrics']['unit']
            else:
                changed['metrics']['unit'] = echoed
            with self.subTest(echoed=echoed), self.assertRaises(protocol.ResultError):
                self.validate(changed)
        del self.expected['unit']
        with self.assertRaises(protocol.ResultError):
            self.validate()
        for bad in ({}, {'cpu_percent': 801}, {'memory_gb': True}, {'cpu_percent': 400, 'extra': 1}):
            self.expected['unit'] = self.result['metrics']['unit'] = bad
            with self.subTest(bad=bad), self.assertRaises(protocol.ResultError):
                self.validate()

    def test_unknown_step_fields_are_rejected(self):
        self.result['steps'][0]['command'] = 'arbitrary shell is not a result field'
        with self.assertRaises(protocol.ResultError): self.validate()


if __name__ == '__main__':
    unittest.main()
