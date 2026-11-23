"""Nothing changes for a project that has not turned the cache on.

The shared guest code reaches every project's jobs as soon as it is merged, so this is the contract that matters
most: a job of a project with no cache profile gets the worker's old behaviour, to the byte. The proof is a recorded
trace of the worker from before the cache existed (`tests/golden/inert-worker-trace.json`, made by
`python3 -m tests.inert_harness <base worker.py>`) that the current worker must reproduce exactly: every step's argv,
environment, working directory, timeout and network mode, every change asked of the project account, every bridge,
the runtime file, the printed result and the result file."""
from __future__ import annotations

import ast
import json
import re
import tempfile
import unittest

from desktop_ci import config as project_config
from desktop_ci import remote
from tests import inert_harness as harness
from tests.helpers import ROOT, load_worker, sample_config

GOLDEN = json.loads((ROOT / 'tests' / 'golden' / 'inert-worker-trace.json').read_text())
WORKER = ROOT / 'desktop_ci' / 'guest' / 'worker.py'
# `config_sha256(sample_config())` as computed by desktop_ci/config.py at base commit 41dd7ec, before `[cache]` existed:
# a recorded literal, never recomputed from the current module (recompute it with `git show 41dd7ec:desktop_ci/config.py`
# loaded as the config module). A change to how a config without `[cache]` normalizes changes this digest.
SAMPLE_CONFIG_SHA256 = 'dc5a3722d3dd6f6a5ad71bafa003b53ae230c2ed13e187fde7aab49223526598'


def play(name, patches=None, scenario=None):
    with tempfile.TemporaryDirectory(prefix='desktop-inert-') as scratch:
        return harness.run_job(WORKER, scenario or harness.scenarios()[name], scratch, patches, name='inert_worker')


class WorkerIsByteIdenticalWithoutTheProfile(unittest.TestCase):
    def test_every_scenario_matches_the_trace_recorded_from_the_worker_before_the_cache(self):
        for name in GOLDEN:
            with self.subTest(scenario=name):
                self.assertEqual(play(name), GOLDEN[name])

    def test_the_scenarios_cover_an_argus_shaped_job_and_a_mindhive_shaped_job_green_red_warm_and_bisect(self):
        self.assertEqual(set(GOLDEN), set(harness.scenarios()))
        config = harness.scenarios()['argus-example-green']['config']
        self.assertEqual((config['project'], config['checks']['census'], 'cache' in config), ('argus', 'preflight-history', False))
        census = harness.scenarios()['preflight-census-green']['config']
        self.assertEqual(census['checks']['census'], 'preflight-history')  # a MindHive-shaped job without the profile
        for scenario in harness.scenarios().values():
            self.assertNotIn('cache', scenario['config'])
        real = harness.scenarios()['argus-real-green']['config']  # the frozen copy of Argus's own .desktop-ci.toml
        self.assertEqual((real['project'], real['checks']['census']), ('argus', 'preflight-history'))
        self.assertEqual({n for n in GOLDEN if n.startswith('argus-')},
                         {'argus-example-green', 'argus-example-red', 'argus-example-warm', 'argus-real-green', 'argus-real-red'})

    def test_a_guest_policy_that_allows_the_cache_does_nothing_for_a_config_without_the_table(self):
        for name in ('argus-example-green', 'preflight-census-green', 'tcp-services-green'):
            with self.subTest(scenario=name):
                scenario = dict(harness.scenarios()[name])
                scenario['policy'] = {**scenario['policy'], 'cache': True}
                self.assertEqual(play(name, scenario=scenario), GOLDEN[name])

    def test_the_guest_files_a_job_ships_are_listed_the_same_everywhere(self):
        worker = load_worker()
        receive = re.search(r"assert set\(files\)==(\{[^}]*\})", remote.RECEIVE).group(1)
        self.assertEqual(ast.literal_eval(receive), set(remote.GUEST_FILES))
        self.assertEqual(set(worker.FILES), set(remote.GUEST_FILES))
        self.assertTrue({'cache_server.py', 'cache_promote.py'} <= set(worker.FILES))

    def test_the_harness_notices_a_change_in_a_step_or_in_the_environment(self):
        base = harness.load_worker_file(WORKER, 'inert_base')
        leaked = {**base.CLEAN, 'TURBO_API': 'http://127.0.0.1:47871'}
        self.assertNotEqual(play('argus-example-green', {'CLEAN': leaked}), GOLDEN['argus-example-green'])
        self.assertNotEqual(play('preflight-census-green', {'verify_pins': lambda *a: None}),
                            GOLDEN['preflight-census-green'])

    def test_a_job_that_does_not_use_the_cache_never_touches_any_cache_function(self):
        def forbidden(name):
            def call(*args, **kwargs):
                raise AssertionError(f'{name} was called by a job without a cache profile')
            return call
        names = ('verify_cache_roots', 'evict_cache', 'start_cache_server', 'stop_cache_server', 'promote_green_job',
                 'cache_account', 'drop_cache', 'as_cache')
        for scenario in ('argus-example-green', 'preflight-census-green', 'preflight-census-red', 'preflight-census-warm'):
            with self.subTest(scenario=scenario):
                self.assertEqual(play(scenario, {name: forbidden(name) for name in names}), GOLDEN[scenario])


class ConfigIsUnchangedWithoutTheTable(unittest.TestCase):
    def test_a_config_without_cache_normalizes_without_the_key_and_hashes_as_before(self):
        config = sample_config()
        self.assertNotIn('cache', config)
        self.assertEqual(project_config.config_sha256(config), SAMPLE_CONFIG_SHA256)
        self.assertEqual(sorted(config), sorted(['version', 'project', 'source', 'toolchain', 'env', 'fixture', 'services',
                                                 'setup', 'prepare', 'checks', 'bisect', 'limits']))

    def test_the_examples_do_not_enable_the_cache(self):
        for name in ('pnpm-turbo.desktop-ci.toml', 'monorepo-postgres.desktop-ci.toml'):
            self.assertNotIn('cache', project_config.parse((ROOT / 'examples' / name).read_text()), name)

    def test_provision_writes_the_legacy_policy_files_unless_a_project_is_named_for_the_cache(self):
        script = (ROOT / 'guest' / 'provision.sh').read_text()
        self.assertIn('CACHE_PROJECTS=${CACHE_PROJECTS:-""}', script)
        self.assertIn("""policy_text mindhive '{"persistent_ports": [5450, 6335, 6336], "postgres_majors": []}'""", script)
        self.assertIn("""policy_text argus '{"persistent_ports": [], "postgres_majors": []}'""", script)


if __name__ == '__main__':
    unittest.main()
