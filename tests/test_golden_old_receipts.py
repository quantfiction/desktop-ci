"""Receipt v4 changes nothing for what already exists.

`tests/golden/old-receipts.json` was recorded by `python3 -m tests.golden_harness` from desktop_ci/ at base commit
c59f0d9, before any receipt v4 code: what `verify-receipt` and the writer's validator say about old (schema 3)
receipts, what the census prints for a request with no carry, what a config and a profile without the new fields
normalize and hash to, and what the controller sends and expects for a job without the cache. The inputs are in two
shapes: Argus's (its REAL receipts, `required.json` and `.desktop-ci.toml`, copied read-only into tests/fixtures) and
MindHive's (its shipped config and 33-report profile). The current code must reproduce every record byte for byte.
A change that makes one of these differ is a change for the callers, and needs the lead and the Argus lead first.
"""
from __future__ import annotations

import hashlib
import json
import unittest
from unittest.mock import patch

from desktop_ci import protocol, receipt
from tests import golden_harness as harness
from tests.helpers import ROOT

GOLDEN = json.loads((ROOT / 'tests' / 'golden' / 'old-receipts.json').read_text())
# The frozen copy of the Argus lead's real profile, by SHA-256 (the original is never edited, and neither is the copy).
ARGUS_REQUIRED_SHA256 = '0ed395ea9b8145d07dfa6f4efb76121666452437c294964d607ffacee0445e59'
# Argus's .desktop-ci.toml at its origin/main 9d16abbd (pipelined phases, b21bfb5f), copied byte for byte.
ARGUS_TOML_SHA256 = '019a2f9024c93152a3b017f94672541222e84f7c315fb6954df7eac6fd329592'
ARGUS_RECEIPT_KEYS = ['commit', 'duration_ms', 'exit_code', 'failed_tasks', 'job_id', 'lock_sha256', 'metrics', 'nonce',
                      'operation', 'profile_sha256', 'project', 'required_sha256', 'runner_id', 'schema', 'status',
                      'steps', 'tree']
ARGUS_METRIC_KEYS = ['cache_hits', 'cache_misses', 'critical_skipped', 'failed_tests', 'lint_s', 'report_counts',
                     'reports', 'test_s', 'tests_failed', 'tests_passed', 'tests_pending', 'typecheck_s']


class TheRecordIsWhatItSaysItIs(unittest.TestCase):
    def test_it_was_recorded_from_the_base_commit(self):
        self.assertEqual(GOLDEN['_meta']['recorded_from'][:7], 'c59f0d9')
        self.assertEqual(sorted(GOLDEN), ['_meta', 'census', 'config', 'controller', 'logs', 'verify'])

    def test_the_argus_fixtures_are_the_real_files_and_have_the_real_shape(self):
        raw = harness.fixture_bytes('argus-required.json')
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ARGUS_REQUIRED_SHA256)
        green = harness.fixture_json('argus-receipt-green-9d16abbd.json')
        self.assertEqual((sorted(green), sorted(green['metrics'])), (ARGUS_RECEIPT_KEYS, ARGUS_METRIC_KEYS))
        self.assertEqual((green['schema'], green['project'], green['job_id'][:8], green['metrics']['tests_passed'],
                          len(green['metrics']['report_counts'])), (3, 'argus', '2851eeb9', 5343, 16))
        self.assertEqual(green['required_sha256'], ARGUS_REQUIRED_SHA256)
        red = harness.fixture_json('argus-receipt-red-adc6d7ed.json')
        self.assertEqual((red['schema'], red['exit_code'], red['steps'][-1]['name']), (3, 1, 'application-checks'))

    def test_both_shapes_are_census_preflight_history_with_their_real_report_counts(self):
        worlds = harness.worlds()
        self.assertEqual({w.profile['census'] for w in worlds.values()}, {'preflight-history'})
        self.assertEqual(len(worlds['argus-green'].profile['required_reports']), 16)
        self.assertEqual(len(worlds['mindhive-green'].profile['required_reports']), 33)

    def test_the_argus_config_is_the_pipelined_one(self):
        raw = harness.fixture_bytes('argus.desktop-ci.toml')
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ARGUS_TOML_SHA256)
        self.assertEqual(raw.count(b'"--pipeline"'), 3)  # run = [..., "--pipeline", <phase>] for lint, typecheck, test
        self.assertEqual(raw.count(b'"--all"'), 3)  # warm_run is not pipelined



class VerifyReceiptIsUnchanged(unittest.TestCase):
    def test_every_recorded_verdict_is_reproduced_exactly(self):
        now = harness.verify_corpus()
        self.assertEqual(sorted(now), sorted(GOLDEN['verify']))
        for world, cases in GOLDEN['verify'].items():
            self.assertEqual(sorted(now[world]), sorted(cases), world)
            for name, recorded in cases.items():
                with self.subTest(world=world, case=name):
                    self.assertEqual(now[world][name], recorded)

    def test_the_corpus_covers_green_red_and_every_stable_cause_for_both_shapes(self):
        causes = set()
        for cases in GOLDEN['verify'].values():
            for record in cases.values():
                if isinstance(record, dict) and record.get('stderr', '').startswith('desktop-ci verify-receipt: '):
                    word = record['stderr'].split(': ', 2)[1]
                    causes.add(word.split(' ')[0].rstrip(':'))
        wanted = {'green', 'red', 'schema', 'census_floor', 'step_failed', 'missing_step', 'pin_mismatch',
                  'project_mismatch', 'commit_mismatch', 'tree_mismatch', 'usage'}
        self.assertLessEqual(wanted, causes, sorted(causes))
        for world in ('argus-green', 'mindhive-green'):
            self.assertEqual(GOLDEN['verify'][world]['green']['exit'], 0)
        self.assertEqual(GOLDEN['verify']['argus-red']['red']['exit'], 1)
        self.assertEqual(GOLDEN['verify']['mindhive-green']['red-mindhive']['exit'], 1)

    def test_the_writers_own_validator_agrees_with_the_verifier_on_each_recorded_green(self):
        for world in ('argus-green', 'mindhive-green'):
            self.assertEqual(GOLDEN['verify'][world]['green']['writer'], 'ok', world)

    def test_the_record_notices_a_change_in_a_verdict_or_in_the_writer(self):
        worlds = harness.worlds()
        with patch.object(protocol, 'validate_result', lambda raw, expected, status: json.loads(raw)):
            changed = harness.case_record(worlds['argus-green'], 'schema-4-receipt',
                                          dict(harness.green_cases())['schema-4-receipt'])
        self.assertNotEqual(changed, GOLDEN['verify']['argus-green']['schema-4-receipt'])
        with patch.object(receipt, 'repo_facts', lambda repo, commit: ('0' * 40, worlds['argus-green'].config)):
            tree = harness.run_verify(worlds['argus-green'], harness.fixture_bytes('argus-receipt-green-9d16abbd.json'),
                                      extra_args=['--json'], patched=False)
        self.assertNotEqual(tree, GOLDEN['verify']['argus-green']['green'])


class CensusIsUnchanged(unittest.TestCase):
    def test_every_recorded_census_output_is_reproduced_exactly(self):
        now = harness.census_corpus()
        self.assertEqual(sorted(now), sorted(GOLDEN['census']))
        for name, recorded in GOLDEN['census'].items():
            with self.subTest(case=name):
                self.assertEqual(now[name], recorded)

    def test_a_cache_hit_test_task_without_a_report_is_today_a_failure_for_a_profile_that_requires_it(self):
        for shape in ('argus', 'mindhive'):
            record = GOLDEN['census'][f'{shape}/hit-test-task-without-report']
            self.assertEqual(record['exit'], 1)
            self.assertIn('a required test report is missing', record['stdout'])


class LogsAreUnchanged(unittest.TestCase):
    def test_the_command_sent_the_guest_program_and_the_output_are_as_before(self):
        self.assertEqual(harness.logs_corpus(), GOLDEN['logs'])

    def test_a_failed_transport_is_unavailable_and_a_good_one_prints_the_lines(self):
        self.assertEqual(GOLDEN['logs']['default-transport-0']['exit'], 0)
        self.assertEqual(GOLDEN['logs']['default-transport-255']['exit'], 3)
        self.assertEqual(GOLDEN['logs']['default-transport-0']['stdout'], 'line one\nline two\n')


class ConfigAndProfileAreUnchanged(unittest.TestCase):
    def test_configs_and_required_profiles_normalize_and_hash_as_before(self):
        self.assertEqual(harness.config_corpus(), GOLDEN['config'])

    def test_a_profile_pin_is_the_hash_of_the_file_bytes_so_an_unedited_profile_keeps_its_pin(self):
        for name in ('argus-required.json', 'mindhive-required.json'):
            self.assertEqual(GOLDEN['config']['profiles'][name]['file_sha256'],
                             hashlib.sha256(harness.fixture_bytes(name)).hexdigest(), name)


class ControllerIsUnchangedForAJobWithoutTheCache(unittest.TestCase):
    def test_the_request_the_expectation_and_the_result_file_are_as_before(self):
        now = harness.controller_corpus()
        self.assertEqual(sorted(now), sorted(GOLDEN['controller']))
        for name, recorded in GOLDEN['controller'].items():
            with self.subTest(project=name):
                self.assertEqual(now[name], recorded)

    def test_argus_runs_take_the_state_lock_then_the_named_locks_in_sorted_order_all_exclusive(self):
        for name, record in GOLDEN['controller'].items():
            self.assertEqual(record['lock_flock_mode'], 'LOCK_EX', name)
            self.assertEqual(record['locks_taken_in_order'][0][0], '<scratch>/state/desktop-ci/desktop.lock', name)
        real = GOLDEN['controller']['argus-with-desktop-ci-locks']
        self.assertEqual([path for path, _ in real['locks_taken_in_order']],
                         ['<scratch>/state/desktop-ci/desktop.lock',
                          '<scratch>/repositories/mindhive/.git/overseer-desktop.lock'])
        every = GOLDEN['controller']['argus-with-every-lock-source']
        self.assertEqual([path for path, _ in every['locks_taken_in_order']],
                         ['<scratch>/state/desktop-ci/desktop.lock', '<scratch>/a.lock', '<scratch>/m.lock',
                          '<scratch>/repositories/mindhive/.git/overseer-desktop.lock', '<scratch>/z.lock'])
        self.assertEqual(GOLDEN['controller']['argus']['locks_taken_in_order'],
                         [['<scratch>/state/desktop-ci/desktop.lock', 2]])

    def test_the_request_has_no_force_field_and_the_expectation_no_schema_or_force(self):
        for name, record in GOLDEN['controller'].items():
            self.assertNotIn('force', record['request_keys'], name)
            self.assertNotIn('force', record['expected_keys'], name)
            self.assertNotIn('schema', record['expected_keys'], name)
            self.assertNotIn('cache', record['result_keys'], name)
            self.assertNotIn('carried', record['result_keys'], name)


if __name__ == '__main__':
    unittest.main()
