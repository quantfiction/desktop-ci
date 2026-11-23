"""The per-project config contract: what it admits and what it refuses."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from desktop_ci import config
from tests.helpers import ROOT, sample_config

EXAMPLES = ROOT / 'tests' / 'fixtures'


def raw(**changes):
    value = {'version': 1, 'project': 'demo',
             'checks': {'phase': [{'name': 'verify', 'task': 'verify'}]}}
    value.update(changes)
    return value


class ExampleConfigTests(unittest.TestCase):
    def test_the_shipped_examples_validate_and_list_their_steps(self):
        mindhive = config.parse((EXAMPLES / 'mindhive.desktop-ci.toml').read_text())
        argus = config.parse((EXAMPLES / 'argus.desktop-ci.toml').read_text())
        steps = config.step_names(mindhive, 'checks')
        # MindHive's gate rows read these two, so their names and relative order are part of the contract.
        self.assertIn('application-checks', steps)
        self.assertEqual(steps[steps.index('fixture-database') + 1], 'fixture-migrations')
        self.assertEqual(config.step_names(mindhive, 'bisect')[-3], 'task-run')
        self.assertNotIn('fixture-database', config.step_names(argus, 'checks'))
        self.assertEqual(argus['services'], [])
        self.assertEqual(argus['env']['ARGUS_TEST_POSTGRES_BIN'], '/usr/lib/postgresql/18/bin')

    def test_checks_and_warm_share_one_step_list_and_bisect_needs_its_template(self):
        cfg = sample_config()
        self.assertEqual(config.step_names(cfg, 'checks'), config.step_names(cfg, 'warm'))
        no_bisect = config.validate(raw())
        with self.assertRaises(config.ConfigError):
            config.step_names(no_bisect, 'bisect')


class RefusalTests(unittest.TestCase):
    def refuse(self, value, pattern=''):
        with self.assertRaisesRegex(config.ConfigError, pattern):
            config.validate(value)

    def test_unknown_keys_versions_and_projects(self):
        self.refuse(raw(surprise=1), 'unknown keys')
        self.refuse(raw(version=2), 'version')
        for project in ('Upper', '../x', 'a b', ''):
            self.refuse(raw(project=project), 'project')

    def test_a_network_step_cannot_follow_a_step_that_may_hold_fixtures(self):
        """Fixtures reach every offline step, and a copy they leave in HOME, the checkout or a process
        outlives any cleanup, so every network step has to come first."""
        net = {'name': 'install', 'run': ['pnpm', 'install'], 'network': True}
        offline = {'name': 'patch', 'run': ['node', 'patch.js']}
        later = {'name': 'more', 'run': ['pnpm', 'add', 'x'], 'network': True}
        config.validate(raw(setup=[net, later, offline]))  # all network steps first: fine
        config.validate(raw(setup=[offline]))
        self.refuse(raw(setup=[net, offline, later]), r'setup\[2\]: a network step cannot follow')
        self.refuse(raw(setup=[offline, net]), r'setup\[1\]: a network step cannot follow')

    def test_env_cannot_change_how_the_sandbox_starts(self):
        for name in ('PATH', 'HOME', 'LD_PRELOAD', 'NODE_OPTIONS', 'MISE_DATA_DIR', 'GIT_DIR', 'PGHOST', 'BASH_ENV',
                     'DESKTOP_CI_PROOF', 'DESKTOP_CI', 'CI', 'lowercase'):
            with self.subTest(name=name):
                self.refuse(raw(env={name: 'x'}), 'cannot be set|invalid')
        self.refuse(raw(env={'GOOD': 'has space'}), 'invalid')
        self.refuse(raw(env={'GOOD': '$(curl x)'}), 'invalid')

    def test_commands_are_a_task_or_an_argv_never_both_never_a_shell_line_with_extras(self):
        self.refuse(raw(setup=[{'name': 'a', 'task': 't', 'run': ['x']}]), 'exactly one')
        self.refuse(raw(setup=[{'name': 'a'}]), 'exactly one')
        self.refuse(raw(setup=[{'name': 'a', 'run': ['x'], 'args': ['y']}]), 'args')
        self.refuse(raw(setup=[{'name': 'source-import', 'run': ['x']}]), 'reserved')
        self.refuse(raw(setup=[{'name': 'a', 'run': ['x']}, {'name': 'a', 'run': ['y']}]), 'repeated')
        self.refuse(raw(prepare=[{'name': 'a', 'run': ['x'], 'network': True}]), 'only \\[\\[setup\\]\\]')
        self.refuse(raw(setup=[{'name': 'a', 'run': ['x'], 'timeout': 99999}]), 'timeout')

    def test_services_stay_inside_the_catalog_and_off_reserved_ports(self):
        self.refuse(raw(service=[{'kind': 'tcp', 'ports': [5433]}]), 'reserved')
        self.refuse(raw(service=[{'kind': 'tcp', 'ports': [80]}]), 'port')
        self.refuse(raw(service=[{'kind': 'mysql', 'ports': [3306]}]), 'kind')
        self.refuse(raw(service=[{'kind': 'tcp', 'ports': [6335]}, {'kind': 'tcp', 'ports': [6335]}]), 'twice')
        self.refuse(raw(service=[{'kind': 'tcp', 'ports': [6335], 'health_http': 'http://example.com/x'}]),
                    'health_http')
        pg = {'kind': 'postgres', 'mode': 'container', 'major': 18, 'port': 55432, 'url_env': 'DB_URL'}
        self.refuse(raw(service=[{**pg, 'job_database': {}}]), 'persistent')
        self.refuse(raw(service=[{**pg, 'url_env': 'PATH'}]), 'cannot be set')
        self.refuse(raw(service=[{**pg, 'settings': ['x; drop']}]), 'settings')
        persistent = {'kind': 'postgres', 'mode': 'persistent', 'port': 5450}
        self.refuse(raw(service=[{**persistent, 'url_env': 'DB_URL'}]), 'container')

    def test_a_job_database_export_cannot_shadow_static_env(self):
        job = {'admin_url_env': 'ADMIN_URL', 'runner_role': 'runner', 'runner_password_env': 'RUNNER_PW',
               'export': {'DATABASE_URL': 'runner'}}
        service = {'kind': 'postgres', 'mode': 'persistent', 'port': 5450, 'job_database': job}
        config.validate(raw(service=[service]))
        self.refuse(raw(service=[service], env={'DATABASE_URL': 'x'}), 'static')
        self.refuse(raw(service=[{**service, 'job_database': {**job, 'export': {'DATABASE_URL': 'owner'}}}]),
                    'admin or runner')

    def test_census_needs_the_phases_it_parses(self):
        phases = [{'name': 'verify', 'task': 'verify'}]
        self.refuse(raw(checks={'census': 'preflight-history', 'phase': phases}), 'lint, typecheck, test')
        self.refuse(raw(checks={'census': 'tap', 'phase': phases}), 'census')
        self.refuse(raw(checks={'phase': []}), 'at least one')

    def test_bisect_template_is_a_closed_set_of_placeholders(self):
        self.refuse(raw(bisect={'run': ['turbo', 'run', 'build']}), 'task')
        self.refuse(raw(bisect={'run': ['turbo', '{task}', '{secret}']}), 'only knows')

    def test_limits_bound_the_job(self):
        self.refuse(raw(limits={'job_seconds': 99999}), 'job_seconds')
        self.refuse(raw(limits={'job_seconds': 1500}, setup=[{'name': 'a', 'run': ['x'], 'timeout': 1400}]), 'timeout')

    def test_unit_limits_stay_inside_the_guest_and_a_plain_config_normalizes_without_them(self):
        plain = config.validate(raw())
        self.assertEqual(plain['limits'], {'job_seconds': 1500})
        self.assertEqual(config.unit_limits(plain), {})
        asked = config.validate(raw(limits={'cpu_percent': 800, 'memory_gb': 16}))
        self.assertEqual(config.unit_limits(asked), {'cpu_percent': 800, 'memory_gb': 16})
        self.assertEqual(config.validate(raw(limits={'cpu_percent': 100}))['limits']['cpu_percent'], 100)
        explicit = config.validate(raw(limits={'cpu_percent': 400}))
        self.assertEqual(config.unit_limits(explicit), {'cpu_percent': 400})
        self.assertNotEqual(config.config_sha256(explicit), config.config_sha256(plain))
        self.assertNotEqual(config.config_sha256(asked), config.config_sha256(plain))
        for limits in ({'cpu_percent': 99}, {'cpu_percent': 801}, {'cpu_percent': 400.0}, {'cpu_percent': '800'},
                       {'cpu_percent': True}, {'memory_gb': 3}, {'memory_gb': 17}, {'memory_gb': '14G'}):
            with self.subTest(limits=limits):
                self.refuse(raw(limits=limits), 'limits.')

    def test_parse_refuses_bad_toml_and_oversized_files(self):
        with self.assertRaisesRegex(config.ConfigError, 'valid TOML'):
            config.parse('version = ')
        with self.assertRaisesRegex(config.ConfigError, 'larger'):
            config.parse('# ' + 'x' * config.MAX_CONFIG_BYTES)

    def test_validation_is_idempotent_so_the_guest_can_recheck_what_the_controller_sent(self):
        text = (EXAMPLES / 'mindhive.desktop-ci.toml').read_text()
        sent = config.parse_toml(text)
        self.assertEqual(config.validate(copy.deepcopy(sent)), config.validate(sent))
        self.assertEqual(config.validate(sent), config.parse(text))


    def test_a_project_name_must_fit_a_guest_account(self):
        config.validate(raw(project='a' * 28))
        self.refuse(raw(project='a' * 29), 'too long')


class RequiredProfileTests(unittest.TestCase):
    def test_the_shipped_example_profile_is_valid(self):
        profile = config.validate_required(json.loads((EXAMPLES / 'mindhive-required.json').read_text()))
        self.assertEqual(profile['phases'], ['lint', 'typecheck', 'test'])
        self.assertEqual(len(profile['required_reports']), 33)

    GOOD = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
            'min_tests_passed': 1000, 'critical_suite_pattern': '(auth|migration)',
            'required_reports': {'web#test.json': 1, 'web#test:live.json': 0}}

    def refuse(self, **changes):
        with self.assertRaises(config.ConfigError):
            config.validate_required({**self.GOOD, **changes})

    def test_a_good_profile_is_normalized_and_idempotent(self):
        once = config.validate_required(copy.deepcopy(self.GOOD))
        self.assertEqual(once, config.validate_required(copy.deepcopy(once)))
        self.assertEqual(list(once['required_reports']), ['web#test.json', 'web#test:live.json'])

    def test_unknown_or_missing_keys_and_bad_values_are_refused(self):
        for changes in ({'extra': 1}, {'version': 2}, {'version': True}, {'phases': []}, {'phases': ['lint', 'lint']},
                        {'phases': ['Lint!']}, {'census': 'none'}, {'census': 'other'}, {'min_tests_passed': 0},
                        {'min_tests_passed': True}, {'critical_suite_pattern': '('}, {'critical_suite_pattern': 'é'},
                        {'required_reports': []}, {'required_reports': {'../x.json': 0}},
                        {'required_reports': {'a.json': -1}}, {'required_reports': {f'r{n}.json': 0 for n in range(65)}}):
            with self.subTest(changes=str(changes)[:60]):
                self.refuse(**changes)
        for key in ('version', 'phases', 'census', 'min_tests_passed', 'required_reports'):
            with self.subTest(missing=key), self.assertRaises(config.ConfigError):
                config.validate_required({k: v for k, v in self.GOOD.items() if k != key})


if __name__ == '__main__':
    unittest.main()
