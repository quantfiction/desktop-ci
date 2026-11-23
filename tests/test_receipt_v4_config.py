"""Receipt v4, step 2a: the optional config and profile fields, and the cache identity.

`[cache] forced_env`, the profile's `force_full_paths`, `max_carried`, `max_unforced_age_hours` and
`max_unforced_greens`, all optional: a config or profile that
omits them normalizes to the same dict, and so hashes to the same value, as before (the goldens pin that too)."""
from __future__ import annotations

import copy
import hashlib
import json
import unittest

from desktop_ci import config
from tests.helpers import ROOT, sample_config

GOOD_PROFILE = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
                'min_tests_passed': 10, 'critical_suite_pattern': None, 'required_reports': {'a.json': 1}}


def cached(**cache):
    raw = {'version': 1, 'project': 'demo', 'toolchain': {'pins': {'node': '24.19.0'}},
           'checks': {'census': 'none', 'phase': [{'name': 'verify', 'task': 'verify'}]},
           'cache': {'turbo': '2.9.12', **cache}}
    return config.validate(raw)


class ForcedEnv(unittest.TestCase):
    def test_a_cache_table_without_forced_env_normalizes_to_just_turbo(self):
        self.assertEqual(cached()['cache'], {'turbo': '2.9.12'})

    def test_nightly_env_is_kept_sorted_beside_forced_env_and_changes_the_hash(self):
        got = cached(forced_env={'PREFLIGHT_FORCE_TESTS': '1'}, nightly_env={'PREFLIGHT_TYPECHECK_TSC': '1', 'GATE_TEST_FULL': '1'})
        self.assertEqual(got['cache'], {'turbo': '2.9.12', 'forced_env': {'PREFLIGHT_FORCE_TESTS': '1'},
                                        'nightly_env': {'GATE_TEST_FULL': '1', 'PREFLIGHT_TYPECHECK_TSC': '1'}})
        self.assertEqual(list(got['cache']['nightly_env']), ['GATE_TEST_FULL', 'PREFLIGHT_TYPECHECK_TSC'])
        forced_only = cached(forced_env={'PREFLIGHT_FORCE_TESTS': '1'})
        self.assertNotIn('nightly_env', forced_only['cache'])
        self.assertNotEqual(config.config_sha256(forced_only), config.config_sha256(got))

    def test_forced_env_is_kept_sorted_and_nothing_else_changes(self):
        got = cached(forced_env={'PREFLIGHT_FORCE_TESTS': '1', 'GATE_TEST_FULL': '1'})
        self.assertEqual(got['cache'], {'turbo': '2.9.12', 'forced_env': {'GATE_TEST_FULL': '1', 'PREFLIGHT_FORCE_TESTS': '1'}})
        self.assertEqual(list(got['cache']['forced_env']), ['GATE_TEST_FULL', 'PREFLIGHT_FORCE_TESTS'])
        without = cached()
        for key in without:
            if key != 'cache':
                self.assertEqual(got[key], without[key], key)

    def test_forced_env_changes_the_config_hash_and_an_empty_one_is_kept_as_empty(self):
        self.assertNotEqual(config.config_sha256(cached()), config.config_sha256(cached(forced_env={'GATE_TEST_FULL': '1'})))
        self.assertEqual(cached(forced_env={})['cache'], {'turbo': '2.9.12', 'forced_env': {}})

    def test_it_is_refused_unless_every_name_and_value_would_be_a_valid_env_entry(self):
        bad = [{'path': '1'}, {'PATH': '1'}, {'HOME': '/x'}, {'lower': '1'}, {'GATE_TEST_FULL': 'a b'},
               {'GATE_TEST_FULL': 1}, {'GATE_TEST_FULL': '$(x)'}, {'GATE_TEST_FULL': 'x' * 513}, 'GATE_TEST_FULL=1', ['A'],
               {f'NAME{i}': '1' for i in range(9)}]
        for key in ('forced_env', 'nightly_env'):
            for value in bad:
                with self.subTest(key=key, value=value), self.assertRaises(config.ConfigError):
                    cached(**{key: value})

    def test_a_forced_env_name_may_not_also_be_a_static_env_or_fixture_or_export_name(self):
        base = {'version': 1, 'project': 'demo', 'toolchain': {'pins': {'node': '24.19.0'}},
                'checks': {'census': 'none', 'phase': [{'name': 'verify', 'task': 'verify'}]}}
        with self.assertRaises(config.ConfigError):
            config.validate({**base, 'env': {'GATE_TEST_FULL': '1'}, 'cache': {'turbo': '2.9.12', 'forced_env': {'GATE_TEST_FULL': '1'}}})
        with self.assertRaises(config.ConfigError):
            config.validate({**base, 'fixture': {'guest_env': ['GATE_TEST_FULL']},
                             'cache': {'turbo': '2.9.12', 'forced_env': {'GATE_TEST_FULL': '1'}}})

    def test_a_cache_env_name_may_not_shadow_a_persistent_postgres_job_database_export(self):
        job = {'admin_url_env': 'ADMIN_URL', 'runner_role': 'runner', 'runner_password_env': 'RUNNER_PW',
               'export': {'DATABASE_URL': 'runner'}}
        base = {'version': 1, 'project': 'demo', 'toolchain': {'pins': {'node': '24.19.0'}},
                'checks': {'census': 'none', 'phase': [{'name': 'verify', 'task': 'verify'}]},
                'service': [{'kind': 'postgres', 'mode': 'persistent', 'port': 5450, 'job_database': job}]}
        config.validate({**base, 'cache': {'turbo': '2.9.12', 'nightly_env': {'OTHER': '1'}}})
        for key in ('forced_env', 'nightly_env'):
            with self.subTest(key=key), self.assertRaises(config.ConfigError):
                config.validate({**base, 'cache': {'turbo': '2.9.12', key: {'DATABASE_URL': 'stub'}}})

    def test_a_nightly_env_name_may_not_also_be_in_forced_env_or_env_or_a_fixture_name(self):
        base = {'version': 1, 'project': 'demo', 'toolchain': {'pins': {'node': '24.19.0'}},
                'checks': {'census': 'none', 'phase': [{'name': 'verify', 'task': 'verify'}]}}
        nightly = {'turbo': '2.9.12', 'nightly_env': {'GATE_TEST_FULL': '1'}}
        for extra in ({'cache': {**nightly, 'forced_env': {'GATE_TEST_FULL': '1'}}}, {'env': {'GATE_TEST_FULL': '1'}, 'cache': nightly},
                      {'fixture': {'guest_env': ['GATE_TEST_FULL']}, 'cache': nightly}):
            with self.subTest(extra=sorted(extra)), self.assertRaises(config.ConfigError):
                config.validate({**base, **extra})

    def test_forced_env_needs_the_cache_table(self):
        raw = {'version': 1, 'project': 'demo', 'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]},
               'forced_env': {'GATE_TEST_FULL': '1'}}
        with self.assertRaises(config.ConfigError):
            config.validate(raw)

    def test_a_config_without_the_cache_table_has_no_cache_key_and_is_not_touched(self):
        self.assertNotIn('cache', sample_config())


class ProfileFields(unittest.TestCase):
    def check(self, **fields):
        return config.validate_required({**copy.deepcopy(GOOD_PROFILE), **fields})

    def test_a_profile_without_the_new_fields_normalizes_exactly_as_before(self):
        got = self.check()
        self.assertEqual(sorted(got), ['census', 'critical_suite_pattern', 'min_tests_passed', 'phases',
                                       'required_reports', 'version'])

    def test_force_full_paths_and_max_carried_are_kept_when_given_and_omitted_when_not(self):
        got = self.check(force_full_paths=['pnpm-lock.yaml', 'turbo.json'], max_carried=12)
        self.assertEqual((got['force_full_paths'], got['max_carried']), (['pnpm-lock.yaml', 'turbo.json'], 12))
        only = self.check(max_carried=0)
        self.assertEqual((only['max_carried'], 'force_full_paths' in only), (0, False))
        self.assertEqual((('force_full_paths' in self.check(force_full_paths=[])), 'max_carried' in self.check(force_full_paths=[])),
                         (True, False))

    def test_the_normalized_form_is_stable_when_validated_again(self):
        once = self.check(force_full_paths=['db/', 'tooling/test-setup/**'], max_carried=3)
        self.assertEqual(once, config.validate_required(copy.deepcopy(once)))

    def test_pathspecs_are_plain_relative_paths_or_globs(self):
        for good in (['pnpm-lock.yaml'], ['tooling/test-setup/'], ['packages/*/package.json'], ['a_b/c-d/e.f@1+2'],
                     ['db/**'], [f'p{i}' for i in range(32)]):
            with self.subTest(good=good):
                self.assertEqual(self.check(force_full_paths=good)['force_full_paths'], good)
        for bad in (['/etc/passwd'], ['../x'], ['a/../b'], [':(exclude)x'], [':/x'], ['-x'], [''], ['a b'], ['a\nb'],
                    ['a;b'], ['$(x)'], ['a' * 201], [1], 'turbo.json', [f'p{i}' for i in range(33)], ['a', 'a'],
                    ['./x'], ['a//b'], ['a/./b'], ['!x'], ['a\\b'], ['é']):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.check(force_full_paths=bad)

    def test_max_carried_is_an_integer_from_zero_to_sixty_four(self):
        for good in (0, 1, 64):
            self.assertEqual(self.check(max_carried=good)['max_carried'], good)
        for bad in (-1, 65, 1.0, True, '3', None, [3]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.check(max_carried=bad)

    def test_the_unforced_bound_fields_are_kept_when_given_and_omitted_when_not(self):
        got = self.check(max_unforced_age_hours=24, max_unforced_greens=20)
        self.assertEqual((got['max_unforced_age_hours'], got['max_unforced_greens']), (24, 20))
        age = self.check(max_unforced_age_hours=1)
        self.assertEqual((age['max_unforced_age_hours'], 'max_unforced_greens' in age), (1, False))
        greens = self.check(max_unforced_greens=1)
        self.assertEqual((greens['max_unforced_greens'], 'max_unforced_age_hours' in greens), (1, False))
        plain = self.check(force_full_paths=[], max_carried=3)
        self.assertFalse({'max_unforced_age_hours', 'max_unforced_greens'} & set(plain))

    def test_max_unforced_age_hours_is_an_integer_from_one_to_seven_hundred_twenty(self):
        for good in (1, 24, 720):
            self.assertEqual(self.check(max_unforced_age_hours=good)['max_unforced_age_hours'], good)
        for bad in (0, -1, 721, 10**9, 1.0, 24.5, True, False, '24', None, [24], {}):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError) as caught:
                self.check(max_unforced_age_hours=bad)
            self.assertIn('required.max_unforced_age_hours must be an integer from 1 to 720', str(caught.exception))

    def test_max_unforced_greens_is_an_integer_from_one_to_the_ledger_history_length(self):
        from desktop_ci import ledger
        self.assertEqual(config.MAX_UNFORCED_GREENS, ledger.MAX_HISTORY)  # a larger limit could never be reached
        for good in (1, 20):
            self.assertEqual(self.check(max_unforced_greens=good)['max_unforced_greens'], good)
        for bad in (0, -1, 21, 10**9, 1.0, True, '20', None, [20]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError) as caught:
                self.check(max_unforced_greens=bad)
            self.assertIn('required.max_unforced_greens must be an integer from 1 to 20', str(caught.exception))

    def test_the_unforced_bound_fields_change_the_profile_hash_only_when_present(self):
        plain = self.check()
        digest = lambda profile: hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest(plain), 'd0f4fc61071a72b19a467a20c3d4f545857cd01789011a2c2c8ed8910fd14819')  # as on f4ba8cb
        self.assertNotEqual(digest(plain), digest(self.check(max_unforced_age_hours=24)))
        self.assertNotEqual(digest(plain), digest(self.check(max_unforced_greens=20)))
        once = self.check(max_unforced_age_hours=24, max_unforced_greens=20)
        self.assertEqual(once, config.validate_required(copy.deepcopy(once)))  # and the normal form is stable

    def test_the_mindhive_example_profile_normalizes_and_hashes_as_it_did_before_the_bound_fields(self):
        """Pinned on f4ba8cb: the file a caller pins (the sha256 of its bytes, the `required_sha256` of a receipt) and the
        dict it normalizes to (what the guest compares, `validate_required(required) == required`)."""
        raw = (ROOT / 'tests' / 'fixtures' / 'mindhive-required.json').read_bytes()
        normalized = config.validate_required(json.loads(raw))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), 'a1b156c398c4008c5083830caf864ae3f91eadad9fea7ff38c8ee54dbdfe55ea')
        self.assertEqual(hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest(),
                         '762cf1300577a14d26adc4f9cb6f669b63d60d9948ab0efca465951e1ed8acc9')
        self.assertEqual(sorted(normalized), ['census', 'critical_suite_pattern', 'min_tests_passed', 'phases',
                                              'required_reports', 'version'])
        self.assertEqual(len(normalized['required_reports']), 33)

    def test_the_argus_cache_candidate_is_the_pinned_argus_profile_with_only_the_cache_bounds_added(self):
        raw = (ROOT / 'tests' / 'fixtures' / 'argus-required-cache-candidate.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '5327f74a90317b5b2b96a82befb2c046409ac201600ad34c400cafb4e5fa8c4f')
        candidate = config.validate_required(json.loads(raw))
        pinned = config.validate_required(json.loads((ROOT / 'tests' / 'fixtures' / 'argus-required.json').read_text()))
        added = {key: candidate.pop(key) for key in ('force_full_paths', 'max_carried', 'max_unforced_age_hours',
                                                     'max_unforced_greens')}
        self.assertEqual(candidate, pinned)
        self.assertEqual((added['max_carried'], added['max_unforced_age_hours'], added['max_unforced_greens']),
                         (len(pinned['required_reports']), 24, 20))
        self.assertNotIn('scripts/', added['force_full_paths'])
        self.assertNotIn('db/', added['force_full_paths'])

    def test_unknown_profile_keys_are_still_refused(self):
        with self.assertRaises(config.ConfigError):
            self.check(force_full_path=['x'])

    def test_the_real_profiles_still_validate_to_their_recorded_normalized_form(self):
        golden = json.loads((ROOT / 'tests' / 'golden' / 'old-receipts.json').read_text())['config']['profiles']
        for name in ('argus-required.json', 'mindhive-required.json'):
            raw = json.loads((ROOT / 'tests' / 'fixtures' / name).read_text())
            self.assertEqual(config.validate_required(raw), golden[name]['normalized'], name)


class CacheIdentity(unittest.TestCase):
    """The host-side ledger is valid for one project, one set of toolchain pins and one Turbo version."""

    def test_it_is_a_stable_sha256_of_exactly_those_three_inputs(self):
        one = config.cache_identity('argus', {'node': '24.19.0', 'pnpm': '10.33.4'}, '2.9.12')
        self.assertRegex(one, r'^[0-9a-f]{64}$')
        self.assertEqual(one, config.cache_identity('argus', {'pnpm': '10.33.4', 'node': '24.19.0'}, '2.9.12'))
        for other in (config.cache_identity('mindhive', {'node': '24.19.0', 'pnpm': '10.33.4'}, '2.9.12'),
                      config.cache_identity('argus', {'node': '24.19.1', 'pnpm': '10.33.4'}, '2.9.12'),
                      config.cache_identity('argus', {'node': '24.19.0'}, '2.9.12'),
                      config.cache_identity('argus', {'node': '24.19.0', 'pnpm': '10.33.4'}, '2.9.13')):
            self.assertNotEqual(one, other)

    def test_forced_env_and_other_config_do_not_change_it(self):
        base, forced = cached(), cached(forced_env={'GATE_TEST_FULL': '1'})
        ident = lambda c: config.cache_identity(c['project'], c['toolchain']['pins'], c['cache']['turbo'])
        self.assertEqual(ident(base), ident(forced))

    def test_it_is_recorded_literally_so_that_a_change_to_it_is_a_deliberate_one(self):
        self.assertEqual(config.cache_identity('demo', {'node': '24.19.0'}, '2.9.12'),
                         '3e46fb92383ad714c2fef4a7c437d25ea84ee128c1935056b7ac3ab434cf8ee9')


if __name__ == '__main__':
    unittest.main()
