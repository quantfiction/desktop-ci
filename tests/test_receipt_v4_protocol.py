"""Receipt v4, step 2b: the schema 4 result shape and the rules the writer's validator applies to it.

Schema 3 is untouched (the goldens pin it). Schema 4 is a result that says how the Turbo cache was used for the
job: `cache` is `used`, `forced` or `unavailable`, and `carried` names the test reports a cache hit stood in for
(`{report: {hash, origin_job, origin_commit}}`). The controller says which it expects (`schema`, `force`)."""
from __future__ import annotations

import copy
import json
import unittest

from desktop_ci import protocol

HASH = '9fb6db39ac2c17cb'
ORIGIN = {'hash': HASH, 'origin_job': 'a' * 32, 'origin_commit': 'b' * 40}


class Base(unittest.TestCase):
    def setUp(self):
        self.expected = {'job_id': 'a' * 32, 'nonce': 'b' * 64, 'commit': 'c' * 40, 'tree': 'd' * 40, 'lock_sha256': 'e' * 64,
                         'profile_sha256': 'f' * 64, 'operation': 'checks',
                         'runner_id': '12345678-1234-1234-1234-123456789abc',
                         'step_names': ['install', 'setup', 'checks'], 'census_required': True, 'project': 'demo',
                         'required': None, 'required_sha256': None}
        self.result = {key: value for key, value in self.expected.items()
                       if key not in ('step_names', 'census_required', 'required')}
        self.result.update(schema=3, status='complete', exit_code=0, duration_ms=30,
                           steps=[{'name': n, 'exit_code': 0, 'duration_ms': 10} for n in self.expected['step_names']],
                           failed_tasks=[],
                           metrics={'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 8, 'tests_failed': 0,
                                    'tests_pending': 0, 'critical_skipped': 0, 'reports': 2,
                                    'report_counts': {'web.json': 5, 'db.json': 3},
                                    'cache_hits': 1, 'cache_misses': 1, 'failed_tests': []})

    def v4(self, cache='used', carried=None, expected_force=None):
        """Make the case a schema 4 job (and its expectation), as the controller will ask for it."""
        self.result.update(schema=4, cache=cache, carried={} if carried is None else carried)
        self.expected['schema'] = 4
        if expected_force is not None:
            self.expected['force'] = expected_force
        return self

    def validate(self, result=None, expected=None):
        return protocol.validate_result(json.dumps(self.result if result is None else result).encode(),
                                        self.expected if expected is None else expected, 0)

    def refused(self, pattern=None, **kwargs):
        with self.assertRaises(protocol.ResultError) as raised:
            self.validate(**kwargs)
        if pattern:
            self.assertRegex(str(raised.exception), pattern)


class SchemaThreeIsAsBefore(Base):
    def test_a_schema_3_result_is_accepted_and_has_neither_cache_nor_carried(self):
        self.assertEqual(self.validate(), self.result)
        for key in ('cache', 'carried'):
            changed = copy.deepcopy(self.result)
            changed[key] = 'used' if key == 'cache' else {}
            with self.subTest(key=key):
                self.refused('Unexpected response fields', result=changed)

    def test_an_expectation_for_schema_3_may_name_it_but_never_force(self):
        self.expected['schema'] = 3
        self.assertEqual(self.validate(), self.result)
        self.expected['force'] = False
        self.refused('Invalid controller expectation')

    def test_a_schema_4_result_is_not_accepted_when_the_job_was_not_asked_to_use_the_cache(self):
        self.v4()
        del self.expected['schema']
        self.refused('Unexpected response fields')

    def test_a_schema_3_result_is_not_accepted_when_schema_4_was_expected(self):
        self.expected['schema'] = 4
        self.refused('Unexpected response fields')

    def test_the_default_shape_check_keeps_refusing_schema_4_fields(self):
        """`validate_shape` with no schema named is what verify-receipt calls until it learns schema 4."""
        self.v4()
        with self.assertRaisesRegex(protocol.ResultError, 'Unexpected response fields'):
            protocol.validate_shape(self.result)
        self.result['carried'] = {}
        del self.result['cache']
        with self.assertRaises(protocol.ResultError):
            protocol.validate_shape(self.result, schema=4)


class SchemaFourShape(Base):
    def test_green_used_with_no_carried_reports_is_accepted(self):
        self.assertEqual(self.v4().validate(), self.result)

    def test_each_cache_value_is_accepted_for_the_matching_expectation(self):
        self.assertEqual(self.v4('used').validate()['cache'], 'used')
        self.assertEqual(self.v4('unavailable').validate()['cache'], 'unavailable')
        self.assertEqual(self.v4('forced', expected_force=True).validate()['cache'], 'forced')

    def test_cache_must_be_one_of_the_three_words(self):
        for bad in ('USED', 'hit', '', None, True, 1, ['used'], 'used '):
            with self.subTest(bad=bad):
                self.v4()
                self.result['cache'] = bad
                self.refused('cache')

    def test_a_forced_request_gets_forced_and_a_normal_one_never_does(self):
        self.v4('used', expected_force=True)
        self.refused('does not match the request')
        self.v4('unavailable', expected_force=True)
        self.refused('does not match the request')
        self.v4('forced', expected_force=False)
        self.refused('does not match the request')
        self.v4('forced')
        self.refused('does not match the request')

    def test_schema_4_needs_both_fields_and_no_others(self):
        for key in ('cache', 'carried'):
            self.v4()
            del self.result[key]
            with self.subTest(missing=key):
                self.refused('Unexpected response fields')
        self.v4()
        self.result['extra'] = 1
        self.refused('Unexpected response fields')

    def test_the_schema_field_must_be_the_expected_integer(self):
        for bad in (True, 4.0, '4', 3, 5, None):
            self.v4()
            self.result['schema'] = bad
            with self.subTest(bad=bad):
                self.refused('Unsupported or incomplete response|Unexpected response fields')

    def test_the_expected_schema_must_be_3_or_4_and_force_a_bool(self):
        for bad in (2, 5, True, '4', None):
            self.v4()
            self.expected['schema'] = bad
            with self.subTest(schema=bad):
                self.refused('Invalid controller expectation')
        for bad in (1, 'yes', None):
            self.v4()
            self.expected['force'] = bad
            with self.subTest(force=bad):
                self.refused('Invalid controller expectation')

    def test_a_nightly_expectation_is_exactly_true_and_needs_schema_4_and_force(self):
        self.v4('forced', expected_force=True)
        self.expected['nightly'] = True
        self.assertEqual(self.validate()['cache'], 'forced')
        for bad in (False, 1, 'yes', None):
            self.expected['nightly'] = bad
            with self.subTest(nightly=bad):
                self.refused('Invalid controller expectation')
        for force in (False, None):
            self.v4('used', expected_force=force)
            self.expected['nightly'] = True
            with self.subTest(force=force):
                self.refused('Invalid controller expectation')
        self.expected.update(schema=3, nightly=True)
        self.refused('Invalid controller expectation')


class Carried(Base):
    def carried(self, **names):
        return {n: copy.deepcopy(ORIGIN) for n in names} or {'web.json': copy.deepcopy(ORIGIN)}

    def test_a_carried_report_must_be_in_the_report_counts_and_is_accepted(self):
        self.assertEqual(self.v4(carried=self.carried()).validate()['carried'], self.carried())

    def test_carried_names_outside_the_report_counts_are_refused(self):
        self.v4(carried={'ghost.json': copy.deepcopy(ORIGIN)})
        self.refused('Invalid carried')

    def test_each_origin_has_exactly_a_16_hex_hash_a_32_hex_job_and_a_40_hex_commit(self):
        bad = [{**ORIGIN, 'hash': 'ABCDEF0123456789'}, {**ORIGIN, 'hash': '9fb6'}, {**ORIGIN, 'origin_job': 'a' * 31},
               {**ORIGIN, 'origin_commit': 'b' * 39}, {**ORIGIN, 'origin_commit': 'B' * 40},
               {'hash': HASH, 'origin_job': 'a' * 32}, {**ORIGIN, 'extra': 'x'}, {**ORIGIN, 'hash': 7}, [], None, 'x']
        for origin in bad:
            with self.subTest(origin=origin):
                self.v4(carried={'web.json': origin})
                self.refused('Invalid carried')

    def test_carried_must_be_an_object_with_report_names_and_at_most_64(self):
        for bad in ([], None, 'x', [['web.json', ORIGIN]]):
            self.v4()
            self.result['carried'] = bad
            with self.subTest(bad=bad):
                self.refused('Invalid carried')
        self.v4(carried={'not a name': copy.deepcopy(ORIGIN)})
        self.refused('Invalid carried')

    def test_more_than_64_are_refused_by_shape_even_when_the_profile_is_silent(self):
        names = {f'r{i}.json': 1 for i in range(65)}
        self.result['metrics'].update(report_counts=names, reports=65, tests_passed=65)
        self.v4(carried={n: copy.deepcopy(ORIGIN) for n in names})
        self.refused('Invalid report counts|Invalid carried')

    def test_carried_only_comes_with_cache_used_and_a_green_job(self):
        for cache, force in (('unavailable', None), ('forced', True)):
            self.v4(cache, carried=self.carried(), expected_force=force)
            with self.subTest(cache=cache):
                self.refused('Invalid carried')
        self.v4('used', carried=self.carried())
        self.result.update(exit_code=1, steps=self.result['steps'][:2], failed_tasks=['demo#test'])
        self.result['steps'][-1]['exit_code'] = 1
        self.refused('Invalid carried')

    def test_a_red_job_with_no_carried_reports_is_still_a_valid_schema_4_red(self):
        self.v4('used')
        self.result.update(exit_code=1, steps=self.result['steps'][:2], failed_tasks=['demo#test'])
        self.result['steps'][-1]['exit_code'] = 1
        self.assertEqual(self.validate()['exit_code'], 1)

    def test_carried_reports_count_toward_every_floor_like_run_ones(self):
        self.expected['required'] = {'version': 1, 'phases': ['lint'], 'census': 'preflight-history', 'min_tests_passed': 8,
                                     'critical_suite_pattern': None, 'required_reports': {'web.json': 5, 'db.json': 3}}
        self.expected['required_sha256'] = self.result['required_sha256'] = '1' * 64
        both = {'web.json': copy.deepcopy(ORIGIN), 'db.json': copy.deepcopy(ORIGIN)}
        self.assertEqual(sorted(self.v4(carried=both).validate()['carried']), ['db.json', 'web.json'])

    def test_a_carried_report_that_is_below_its_floor_is_as_short_as_a_run_one(self):
        self.expected['required'] = {'version': 1, 'phases': ['lint'], 'census': 'preflight-history', 'min_tests_passed': 8,
                                     'critical_suite_pattern': None, 'required_reports': {'web.json': 6}}
        self.expected['required_sha256'] = self.result['required_sha256'] = '1' * 64
        self.v4(carried=self.carried())
        self.refused('required test report')


class MaxCarried(Base):
    def profile(self, **extra):
        profile = {'version': 1, 'phases': ['lint'], 'census': 'preflight-history', 'min_tests_passed': 8,
                   'critical_suite_pattern': None, 'required_reports': {'web.json': 5}, **extra}
        self.expected['required'], self.expected['required_sha256'] = profile, '1' * 64
        self.result['required_sha256'] = '1' * 64
        return profile

    def test_the_bound_is_enforced_when_the_profile_names_it(self):
        carried = {'web.json': copy.deepcopy(ORIGIN), 'db.json': copy.deepcopy(ORIGIN)}
        for limit, ok in ((2, True), (3, True), (1, False), (0, False)):
            self.profile(max_carried=limit)
            self.v4(carried=carried)
            with self.subTest(limit=limit):
                if ok:
                    self.assertEqual(len(self.validate()['carried']), 2)
                else:
                    self.refused('Too many carried reports')

    def test_zero_means_a_fully_cold_receipt_which_carries_nothing(self):
        self.profile(max_carried=0)
        self.assertEqual(self.v4('used').validate()['carried'], {})

    def test_no_bound_in_the_profile_means_the_shape_limit_only(self):
        self.profile()
        carried = {'web.json': copy.deepcopy(ORIGIN), 'db.json': copy.deepcopy(ORIGIN)}
        self.assertEqual(len(self.v4(carried=carried).validate()['carried']), 2)

    def test_the_shared_check_is_one_function_a_caller_can_tighten_but_never_loosen(self):
        carried = {'a.json': 1, 'b.json': 2, 'c.json': 3}
        protocol.check_carried_limit(carried, None)
        protocol.check_carried_limit(carried, 3)
        for limit in (2, 0):
            with self.assertRaisesRegex(protocol.ResultError, 'Too many carried reports'):
                protocol.check_carried_limit(carried, limit)
        self.assertEqual(protocol.tightest_carried_limit(None, None), None)
        self.assertEqual(protocol.tightest_carried_limit(5, None), 5)
        self.assertEqual(protocol.tightest_carried_limit(5, 2), 2)
        self.assertEqual(protocol.tightest_carried_limit(2, 9), 2)
        self.assertEqual(protocol.tightest_carried_limit(None, 0), 0)

    def test_a_schema_3_result_with_a_profile_that_has_max_carried_is_unaffected(self):
        self.profile(max_carried=0)
        self.assertEqual(self.validate(), self.result)


if __name__ == '__main__':
    unittest.main()
