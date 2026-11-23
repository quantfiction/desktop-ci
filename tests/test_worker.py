"""Guest cache admission must not cross execution-profile boundaries."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from desktop_ci import protocol
from tests.helpers import as_current_user, load_worker, sample_config


class CacheProfileTests(unittest.TestCase):
    def project(self, worker, temp, name='demo'):
        worker.GATE_HOME = Path(temp)
        worker.configure_workspace(name, 'a' * 64)
        worker.PROJECT_HOME.mkdir(parents=True, mode=0o700, exist_ok=True)

    def test_new_profile_does_not_read_previously_admitted_entries(self):
        worker = load_worker()
        with tempfile.TemporaryDirectory(prefix='desktop-cache-test-') as temp, as_current_user(worker):
            self.project(worker, temp)
            worker.reset_workspace()
            first = (worker.REPO, worker.JOB_CACHE)
            (worker.JOB_CACHE / 'old-entry.tar.zst').write_text('old profile')
            worker.configure_workspace('demo', 'b' * 64)
            worker.reset_workspace()
            # Nothing survives into the next job, whatever its profile: no cache is ever read back.
            self.assertFalse(first[1].exists())
            self.assertFalse((worker.JOB_CACHE / 'old-entry.tar.zst').exists())
            self.assertEqual(worker.CLEAN['TURBO_CACHE_DIR'], str(worker.JOB_CACHE))
            self.assertTrue(all(old != new for old, new in zip(first, (worker.REPO, worker.JOB_CACHE))))
            worker.configure_workspace('demo', 'a' * 64)
            self.assertEqual(first, (worker.REPO, worker.JOB_CACHE))

    def test_toolchain_os_and_code_changes_change_the_cache_namespace(self):
        worker = load_worker()
        hashes = {name: 'a' * 64 for name in worker.FILES}
        original = worker.profile_sha256(hashes)
        for key in ('ubuntu', 'architecture'):
            with self.subTest(key=key), patch.dict(worker.PROFILE, {key: 'different'}):
                self.assertNotEqual(original, worker.profile_sha256(hashes))
        self.assertNotEqual(original, worker.profile_sha256({**hashes, 'worker.py': 'b' * 64}))
        pinned = worker.profile_sha256(hashes, 'demo', {'node': '24.19.0'})
        self.assertNotEqual(pinned, worker.profile_sha256(hashes, 'demo', {'node': '24.20.0'}))
        self.assertNotEqual(pinned, worker.profile_sha256(hashes, 'other', {'node': '24.19.0'}))

    def test_symlinked_profile_parent_cannot_redirect_setup(self):
        worker = load_worker()
        with tempfile.TemporaryDirectory(prefix='desktop-cache-test-') as temp, as_current_user(worker):
            self.project(worker, temp)
            outside = Path(temp) / 'outside'
            outside.mkdir()
            (worker.PROJECT_HOME / 'profiles').symlink_to(outside, target_is_directory=True)
            worker.reset_workspace()
            self.assertEqual(list(outside.iterdir()), [])

    def test_invalid_profile_cannot_escape_its_namespace(self):
        worker = load_worker()
        for value in ('../escape', '', 'a' * 63, 'A' * 64):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.configure_workspace('demo', value)
        for project in ('../escape', '', 'Upper', 'a/b', 'a' * 29):
            with self.subTest(project=project), self.assertRaises(ValueError):
                worker.configure_workspace(project, 'a' * 64)

    def test_projects_never_share_a_workspace_or_home(self):
        worker = load_worker()
        worker.configure_workspace('one', 'a' * 64)
        first = (worker.PROJECT_HOME, worker.HOME, worker.REPO, worker.JOB_CACHE)
        worker.configure_workspace('two', 'a' * 64)
        second = (worker.PROJECT_HOME, worker.HOME, worker.REPO, worker.JOB_CACHE)
        self.assertTrue(all(a != b and not a.is_relative_to(b) and not b.is_relative_to(a) for a, b in zip(first, second)))


class FailFastTests(unittest.TestCase):
    """A gate stops at its first red phase; warming still runs everything."""

    def run_checks(self, operation, red_phase):
        """Run the real application-checks command against a preflight stub (and a mise stub)."""
        worker = load_worker()
        with tempfile.TemporaryDirectory(prefix='desktop-checks-test-') as temp:
            scripts = Path(temp) / 'scripts'
            scripts.mkdir()
            (scripts / 'preflight.sh').write_text(
                'echo "$*" >> calls.txt\ncase "$*" in *--%s-only*) exit 1;; esac\n' % red_phase)
            mise = Path(temp) / 'mise'
            mise.write_text('#!/bin/sh\n[ "$1 $2" = "exec --" ] || exit 99\nshift 2\nexec "$@"\n')
            mise.chmod(0o755)
            worker.MISE = str(mise)
            code = subprocess.run(['/bin/bash', '-c', worker.check_command(sample_config(), operation)], cwd=temp,
                                  check=False, timeout=20).returncode
            return code, (Path(temp) / 'calls.txt').read_text().splitlines()

    def test_gate_stops_after_the_first_red_phase_without_all(self):
        code, calls = self.run_checks('checks', 'lint')
        self.assertEqual(code, 1)
        self.assertEqual(calls, ['--no-build --lint-only'])
        code, calls = self.run_checks('checks', 'typecheck')
        self.assertEqual((code, len(calls)), (1, 2))

    def test_green_gate_runs_every_phase(self):
        code, calls = self.run_checks('checks', 'none')
        self.assertEqual(code, 0)
        self.assertEqual(calls, ['--no-build --lint-only', '--no-build --typecheck-only', '--no-build --test-only'])

    def test_warm_keeps_every_phase_and_all(self):
        code, calls = self.run_checks('warm', 'lint')
        self.assertEqual(code, 1)
        self.assertEqual(calls, ['--all --no-build --lint-only', '--all --no-build --typecheck-only',
                                 '--all --no-build --test-only'])


class StepAndServiceTests(unittest.TestCase):
    def test_tasks_and_commands_both_run_through_mise(self):
        worker = load_worker()
        task = {'task': 'verify', 'argv': None, 'args': ['--flag']}
        run = {'task': None, 'argv': ['bash', 'x.sh'], 'args': [], 'warm_argv': ['bash', 'x.sh', '--all']}
        self.assertEqual(worker.mise_argv(task), [worker.MISE, 'run', 'verify', '--', '--flag'])
        self.assertEqual(worker.mise_argv({**task, 'args': []}), [worker.MISE, 'run', 'verify'])
        self.assertEqual(worker.mise_argv(run), [worker.MISE, 'exec', '--', 'bash', 'x.sh'])
        self.assertEqual(worker.mise_argv(run, warm=True), [worker.MISE, 'exec', '--', 'bash', 'x.sh', '--all'])

    def test_a_config_asking_beyond_the_guest_policy_is_refused(self):
        worker = load_worker()
        tcp = sample_config(service=[{'kind': 'tcp', 'ports': [6335]}])
        pg = sample_config(service=[{'kind': 'postgres', 'mode': 'container', 'major': 18, 'port': 55432,
                                     'url_env': 'TEST_DB_URL'}])
        ok = {'persistent_ports': [6335], 'postgres_majors': [18]}
        worker.check_services_against_policy(tcp, ok)
        worker.check_services_against_policy(pg, ok)
        for config, policy in ((tcp, {'persistent_ports': [], 'postgres_majors': []}),
                               (pg, {'persistent_ports': [6335], 'postgres_majors': [16]})):
            with self.assertRaises(AssertionError):
                worker.check_services_against_policy(config, policy)

    def test_pins_must_match_the_active_toolchain(self):
        worker = load_worker()
        with tempfile.TemporaryDirectory(prefix='desktop-pins-test-') as temp:
            log = Path(temp) / 'listing.json'
            log.write_text('mise WARN  unknown field in mise.toml:191:2: commands_meta\n' + json.dumps({'node': [{'version': '24.19.0', 'active': True}],
                                       'github:x/y': [{'version': '1.0.0', 'active': True}]}))
            worker.verify_pins(log, {'node': '24.19.0', 'github:x/y': '1.0.0'})
            for pins in ({'node': '24.20.0'}, {'pnpm': '10.0.0'}):
                with self.assertRaises(AssertionError):
                    worker.verify_pins(log, pins)


class ResultBudgetTests(unittest.TestCase):
    """The optional task_times must never push a valid result past the controller's size cap."""

    NAMES = ['source-import', 'toolchain-install', 'toolchain-verify', 'network-proof', 'application-checks']

    def red_result(self, worker, times):
        # About as large as a valid red can get: a full failed-task list, failed-test list and report manifest.
        metrics = worker.empty_metrics()
        metrics.update(
            tests_failed=50, failed_tests=[('t' * 296 + f'{n:04d}') for n in range(50)],
            report_counts={f'@scope+{"r" * 180}{n:02d}#test.json': 1 for n in range(64)})
        if times is not None:
            metrics['task_times'] = times
        steps = [{'name': name, 'exit_code': 0, 'duration_ms': 1} for name in self.NAMES[:-1]]
        steps.append({'name': self.NAMES[-1], 'exit_code': 1, 'duration_ms': 1})
        state = {'exit_code': 1, 'steps': steps, 'metrics': metrics,
                 'failed_tasks': [f'@scope/{"p" * 145}{n:03d}#test' for n in range(128)]}
        request = {'required_sha256': None, 'nonce': 'b' * 64, 'profile_sha256': 'f' * 64, 'operation': 'checks',
                   'runner_id': '12345678-1234-1234-1234-123456789abc'}
        manifest = {'commit': 'c' * 40, 'tree': 'd' * 40, 'lock_sha256': 'e' * 64}
        return worker.build_result(Path('/x/' + 'a' * 32), request, {'project': 'demo'}, manifest, state, 12.5), request

    def validate(self, worker, result, request):
        expected = {'job_id': 'a' * 32, 'nonce': request['nonce'], 'commit': 'c' * 40, 'tree': 'd' * 40,
                    'lock_sha256': 'e' * 64, 'profile_sha256': 'f' * 64, 'operation': 'checks',
                    'runner_id': request['runner_id'], 'step_names': self.NAMES, 'census_required': True,
                    'project': 'demo', 'required': None, 'required_sha256': None}
        return protocol.validate_result(worker.serialized(result).encode(), expected, 0)

    def times(self, count, name_length=140):
        return [{'task': f'@scope/{"q" * name_length}{n:03d}#test', 'cache': 'MISS', 'seconds': 500 - n, 'exit_code': 0}
                for n in range(count)]

    def test_the_guest_cap_is_the_controllers(self):
        self.assertEqual(load_worker().RESULT_LIMIT, protocol.MAX_RESULT_BYTES)

    def test_a_near_limit_red_result_stays_valid_with_task_times_trimmed_from_the_fastest_end(self):
        worker = load_worker()
        full = self.times(70)  # what the census may hand over: about 16 KiB
        self.assertLessEqual(len(json.dumps(full)), 16384)
        result, request = self.red_result(worker, full)
        bare, _ = self.red_result(worker, None)
        self.assertLess(len(worker.serialized(bare)), protocol.MAX_RESULT_BYTES)  # valid without them
        self.assertGreater(len(worker.serialized(result)), protocol.MAX_RESULT_BYTES)  # but not with all of them
        with self.assertRaises(protocol.ResultError):
            self.validate(worker, result, request)
        fitted = worker.fit_task_times(result)
        kept = fitted['metrics']['task_times']
        self.assertTrue(0 < len(kept) < len(full) and kept == full[:len(kept)])  # a slowest-first prefix
        self.assertLessEqual(len(worker.serialized(fitted).encode()), protocol.MAX_RESULT_BYTES)
        self.assertEqual(self.validate(worker, fitted, request)['metrics']['task_times'], kept)
        self.assertEqual(len(kept), max(n for n in range(len(full) + 1) if len(worker.serialized(
            {**fitted, 'metrics': {**fitted['metrics'], 'task_times': full[:n]}}).encode()) <= protocol.MAX_RESULT_BYTES))

    def test_task_times_are_omitted_when_not_even_one_entry_fits(self):
        worker = load_worker()
        result, _ = self.red_result(worker, self.times(3))
        bare, _ = self.red_result(worker, None)
        one = len(json.dumps(self.times(1)[0])) + 2
        # Pad a field the function does not judge, so that less than one entry of room is left.
        result['failed_tasks'][0] += 'x' * (protocol.MAX_RESULT_BYTES - len(worker.serialized(bare)) - one + 1)
        fitted = worker.fit_task_times(result)
        self.assertNotIn('task_times', fitted['metrics'])
        self.assertLessEqual(len(worker.serialized(fitted).encode()), protocol.MAX_RESULT_BYTES)
        result['metrics']['task_times'] = self.times(3)  # one entry more room: one entry survives
        result['failed_tasks'][0] = result['failed_tasks'][0][:-1 - one]
        self.assertGreaterEqual(len(worker.fit_task_times(result)['metrics'].get('task_times', [])), 1)

    def test_a_result_that_fits_is_left_alone_and_so_is_one_without_task_times(self):
        worker = load_worker()
        small, request = self.red_result(worker, self.times(5, 20))
        self.assertEqual(worker.fit_task_times(small)['metrics']['task_times'], self.times(5, 20))
        bare, _ = self.red_result(worker, None)
        self.assertNotIn('task_times', worker.fit_task_times(bare)['metrics'])

    def test_main_emits_the_fitted_result(self):
        # main() needs a guest; check the wiring: the result it prints and writes comes out of fit_task_times.
        import inspect
        source = inspect.getsource(load_worker().main)
        self.assertIn('fit_task_times(build_result(', source)
        self.assertIn("serialized(result)", source)


if __name__ == '__main__':
    unittest.main()
