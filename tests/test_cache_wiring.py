"""A job of a project that turned the cache on: what the worker does, and what it must never do.

The wiring is played through `worker.main()` against the scripted guest (`tests/inert_harness.py`). The pieces that
need real processes (the cache server, the promote pipeline) run for real with the privilege drop swapped for
"this user", which is how `tests/helpers.py` already treats `setpriv`/`unshare`; the drop itself is proven on the
guest in stage 2."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from desktop_ci import config as project_config
from desktop_ci import remote
from tests import inert_harness as harness
from tests.helpers import ROOT, load_worker, sample_config
from tests.test_cache_promote import Job as PromoteJob, PROFILE, Timeout, ZSTD, green_report, hash_of

WORKER = ROOT / 'desktop_ci' / 'guest' / 'worker.py'
PORT = project_config.CACHE_PORT
CACHE_POLICY = {'persistent_ports': [], 'postgres_majors': [], 'cache': True}


def cache_scenario(operation='checks', exit_code=0, policy=None, **overrides):
    return {'config': sample_config(cache={'turbo': '2.9.12'}, **overrides), 'operation': operation, 'exit': exit_code,
            'policy': policy or CACHE_POLICY, 'task': '@s/web#test' if operation == 'bisect' else None}


def timeline(label, result=None):
    def make(events):
        def call(*args, **kwargs):
            events.append([label])
            return result
        return call
    return harness.Timeline(make)


def recording_promote():
    """A promote that notes how many result lines had been printed when it ran, and for which commit."""
    def make(events):
        return lambda root, manifest, began, seconds, **kwargs: events.append(
            ['promote', sys.stdout.getvalue().count('CI_DESKTOP_RESULT: '), manifest['commit']])
    return harness.Timeline(make)


def realistic_census(request, state, green, carry=False):
    """A census that found one green report, as any real green job with a census does (the scripted default has none)."""
    base = {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 5, 'tests_failed': 0, 'tests_pending': 0,
            'critical_skipped': 0, 'reports': 1, 'report_counts': {'a.json': 5}, 'cache_hits': None, 'cache_misses': None,
            'failed_tests': []}
    return (base, [], []) if carry else (base, [])


def fakes(server=True):
    """Fakes for every cache function that needs a guest, recording where in the job each was called."""
    return {'run_census': realistic_census,
            'verify_cache_roots': timeline('verify_cache_roots'),
            'evict_cache': timeline('evict_cache'),
            'start_cache_server': timeline('start_cache_server', object() if server else None),
            'stop_cache_server': timeline('stop_cache_server'),
            'promote_green_job': recording_promote()}


def play(scenario, patches=None):
    with tempfile.TemporaryDirectory(prefix='desktop-cachejob-') as scratch:
        return harness.run_job(WORKER, scenario, scratch, patches, name='cache_worker')


def steps(trace):
    return [event for event in trace['events'] if event[0] == 'step']


def labels(trace):
    return [event[0] if event[0] != 'step' else 'step:' + event[1] for event in trace['events']]


class CacheJobWiring(unittest.TestCase):
    def test_a_green_checks_job_reads_the_cache_only_in_the_no_network_phase_and_promotes_after_its_verdict(self):
        trace = play(cache_scenario(), fakes())
        order = labels(trace)
        # trust checks and eviction come first, the server only after every networked step is over
        self.assertLess(order.index('verify_cache_roots'), order.index('evict_cache'))
        self.assertLess(order.index('evict_cache'), order.index('step:source-import'))
        last_networked = max(i for i, event in enumerate(trace['events']) if event[0] == 'step' and event[6])
        self.assertLess(last_networked, order.index('start_cache_server'))
        # the bridge to it exists once, and only in the phase that has no network
        bridge = [event for event in trace['events'] if event[0] == 'bridges-outside'][0][1]
        self.assertEqual([b for b in bridge if b[0] == str(PORT)], [[str(PORT), '<scratch>/' + harness.JOB + '/cache.sock']])
        self.assertEqual(json.loads(trace['files']['runtime.json'])['cache'], {'port': PORT})
        self.assertIn(PORT, [event for event in trace['events'] if event[0] == 'bridges-inside'][0][1])
        # nothing outside the inside phase can name the server; the inside phase can, with a fixed non-secret team and token
        for event in steps(trace):
            name, env, public, inside = event[1], event[3], event[6], event[7]
            if inside:
                self.assertEqual((env['TURBO_CACHE'], env['TURBO_API'], env['TURBO_TEAM'], env['TURBO_TOKEN']),
                                 ('local:rw,remote:r', f'http://127.0.0.1:{PORT}', 'desktop-ci', 'desktop-ci'), name)
                self.assertRegex(env['TURBO_CACHE_DIR'], r'/profiles/cache-[0-9a-f]{16}/turbo-job$')
            else:
                self.assertEqual(env['TURBO_CACHE'], 'local:rw', name)
                self.assertFalse({'TURBO_API', 'TURBO_TEAM', 'TURBO_TOKEN'} & set(env), name)
            if public:
                self.assertFalse(inside)
        # the verdict is printed before anything is promoted, and the server is stopped
        promote = [event for event in trace['events'] if event[0] == 'promote']
        self.assertEqual(promote, [['promote', 1, 'c' * 40]])
        self.assertLess(order.index('stop_cache_server'), order.index('promote'))

    def test_no_networked_step_has_the_cache_env_or_a_cache_bridge_even_when_setup_steps_are_networked(self):
        trace = play(cache_scenario(), fakes())
        networked = [event for event in steps(trace) if event[6]]
        self.assertTrue(networked)  # the sample config has a networked install
        for event in networked:
            self.assertFalse(any(key.startswith('TURBO_') and key != 'TURBO_CACHE' and key != 'TURBO_CACHE_DIR' and
                                 key != 'TURBO_TELEMETRY_DISABLED' and key != 'TURBO_DAEMON' for key in event[3]))
        # and the server did not exist while they ran
        first_bridge = labels(trace).index('bridges-outside')
        for index, event in enumerate(trace['events']):
            if event[0] == 'step' and event[6]:
                self.assertLess(index, first_bridge)

    def test_the_checkout_is_at_a_fixed_path_set_by_the_cache_profile_and_not_by_the_workers_code(self):
        first = play(cache_scenario(), fakes())
        paths = {event[4] for event in steps(first)}
        pattern = re.compile(r'<scratch>/gate/projects/demo/profiles/cache-([0-9a-f]{16})/work(/repo)?$')
        self.assertTrue(all(pattern.fullmatch(path) for path in paths), paths)
        self.assertEqual(len({path.split('/work')[0] for path in paths}), 1)  # one fixed checkout for every step

    def test_a_failed_job_a_bisect_and_a_job_without_a_server_promote_nothing_and_need_no_server(self):
        red = play(cache_scenario(exit_code=1), fakes())
        self.assertNotIn('promote', labels(red))
        self.assertIn('stop_cache_server', labels(red))
        bisect = play(cache_scenario(operation='bisect'), fakes())
        self.assertNotIn('promote', labels(bisect))
        warm = play(cache_scenario(operation='warm'), fakes())
        self.assertEqual([e for e in warm['events'] if e[0] == 'promote'], [['promote', 1, 'c' * 40]])

    def test_a_server_that_does_not_answer_means_the_job_runs_without_the_remote_and_the_verdict_is_the_same(self):
        with_server = play(cache_scenario(), fakes())
        without = play(cache_scenario(), fakes(server=False))
        self.assertNotIn('cache', json.loads(without['files']['runtime.json']))
        bridge = [event for event in without['events'] if event[0] == 'bridges-outside'][0][1]
        self.assertFalse([b for b in bridge if b[0] == str(PORT)])
        for event in steps(without):
            self.assertEqual(event[3]['TURBO_CACHE'], 'local:rw')
            self.assertNotIn('TURBO_API', event[3])
        used, unavailable = json.loads(with_server['results'][0]), json.loads(without['results'][0])
        self.assertEqual((used.pop('cache'), unavailable.pop('cache')), ('used', 'unavailable'))
        self.assertEqual(used, unavailable)  # same verdict, same receipt fields; only how the cache served it differs
        self.assertNotIn('stop_cache_server', labels(without))

    def test_the_receipt_of_a_cache_job_differs_from_a_job_without_one_in_exactly_the_schema_4_fields(self):
        cached = json.loads(play(cache_scenario(), fakes())['results'][0])
        with tempfile.TemporaryDirectory(prefix='desktop-plain-') as scratch:
            plain = json.loads(harness.run_job(WORKER, harness.scenarios()['preflight-census-green'], scratch,
                                               name='cache_plain')['results'][0])
        self.assertEqual((plain['schema'], cached['schema']), (3, 4))
        self.assertEqual(set(cached) - set(plain), {'cache', 'carried'})
        self.assertEqual(set(plain) - set(cached), set())
        self.assertEqual({k: v for k, v in cached.items() if k not in ('steps', 'schema', 'cache', 'carried', 'metrics')},
                         {k: v for k, v in plain.items() if k not in ('steps', 'schema', 'metrics')})
        self.assertEqual([s['name'] for s in cached['steps']], [s['name'] for s in plain['steps']])  # no extra steps either

    def test_a_promote_that_fails_for_any_reason_never_changes_the_verdict_or_the_exit(self):
        reference = play(cache_scenario(), fakes())
        # the real promote, on a host with no cache account: it fails inside, logs, and returns
        failing = fakes()
        del failing['promote_green_job']
        trace = play(cache_scenario(), failing)
        self.assertEqual(trace['results'], reference['results'])
        self.assertEqual(trace['stdout'], reference['stdout'])
        self.assertIn('cache-promote.log', trace['root_files'])

    def test_a_config_asking_for_the_cache_against_a_policy_that_does_not_allow_it_is_refused_before_any_work(self):
        for policy in ({'persistent_ports': [], 'postgres_majors': [], 'cache': False}, {**CACHE_POLICY, 'cache': False}):
            with self.subTest(policy=policy), self.assertRaises(AssertionError) as raised:
                play(cache_scenario(policy=policy), fakes())
            self.assertIn('not allowed by the guest policy', str(raised.exception))


class CacheProfile(unittest.TestCase):
    def worker(self, **cache):
        worker = load_worker()
        worker.GATE_HOME = Path('/var/lib/desktop-ci')
        worker.configure_workspace('demo', 'a' * 64, {'turbo': '2.9.12', 'pins': {'node': '24.19.0'}, **cache})
        return worker

    def test_the_checkout_path_follows_the_cache_profile_not_the_execution_profile(self):
        first = self.worker()
        second = load_worker()
        second.GATE_HOME = first.GATE_HOME
        second.configure_workspace('demo', 'b' * 64, {'turbo': '2.9.12', 'pins': {'node': '24.19.0'}})
        self.assertEqual((first.REPO, first.JOB_CACHE, first.CACHE_PROFILE), (second.REPO, second.JOB_CACHE, second.CACHE_PROFILE))
        self.assertRegex(str(first.REPO), r'/projects/demo/profiles/cache-[0-9a-f]{16}/work/repo$')
        plain = load_worker()
        plain.GATE_HOME = first.GATE_HOME
        plain.configure_workspace('demo', 'a' * 64)
        self.assertNotEqual(plain.REPO, first.REPO)
        self.assertIsNone(plain.CACHE)

    def test_project_os_arch_toolchain_and_turbo_version_each_change_the_profile_and_so_the_path(self):
        base = self.worker()
        seen = {base.CACHE_PROFILE}
        for change in ({'turbo': '2.9.13'}, {'pins': {'node': '24.20.0'}}, {'pins': {'node': '24.19.0', 'pnpm': '10.0.0'}}):
            seen.add(self.worker(**change).CACHE_PROFILE)
        other = load_worker()
        other.configure_workspace('other', 'a' * 64, {'turbo': '2.9.12', 'pins': {'node': '24.19.0'}})
        seen.add(other.CACHE_PROFILE)
        for key in ('ubuntu', 'architecture'):
            with patch.dict(base.PROFILE, {key: 'different'}):
                seen.add(base.cache_profile_sha256('demo', {'node': '24.19.0'}, '2.9.12'))
        self.assertEqual(len(seen), 7)

    def test_the_cache_account_is_named_from_the_project_and_a_long_project_name_cannot_have_one(self):
        worker = self.worker()
        self.assertEqual((worker.CACHE_ACCOUNT_NAME, str(worker.CACHE_HOME)), ('cc-demo', '/var/lib/desktop-ci/cache/demo'))
        with self.assertRaises(ValueError):
            load_worker().configure_workspace('a' * 29, 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        load_worker().configure_workspace('a' * 28, 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        self.assertLessEqual(len('cc-' + 'a' * 28), 32)  # the longest cache account name Linux allows


class CacheConfig(unittest.TestCase):
    def validate(self, **overrides):
        return sample_config(**overrides)

    def test_the_table_has_one_key_and_is_normalized_only_when_present(self):
        self.assertEqual(self.validate(cache={'turbo': '2.9.12'})['cache'], {'turbo': '2.9.12'})
        for bad in ({}, {'turbo': ''}, {'turbo': 5}, {'turbo': '2.9.12', 'url': 'http://x'}, {'turbo': '../2'}, 'x', []):
            with self.subTest(table=bad), self.assertRaises(project_config.ConfigError):
                self.validate(cache=bad)

    def test_the_cache_port_is_refused_for_cache_projects_only_and_names_stay_within_a_user_name(self):
        with self.assertRaises(project_config.ConfigError):
            self.validate(cache={'turbo': '2.9.12'}, service=[{'kind': 'tcp', 'ports': [PORT]}])
        self.validate(service=[{'kind': 'tcp', 'ports': [PORT]}])  # a project without a cache is not affected
        with self.assertRaises(project_config.ConfigError):
            self.validate(cache={'turbo': '2.9.12'}, project='a' * 29)
        self.validate(cache={'turbo': '2.9.12'}, project='a' * 28)  # cc- plus 28 characters still fits a Linux user name
        self.validate(project='a' * 28)

    def test_a_repo_cannot_set_turbo_env_itself(self):
        for name in ('TURBO_API', 'TURBO_TOKEN', 'TURBO_TEAM', 'TURBO_CACHE', 'TURBO_CACHE_DIR', 'TURBO_REMOTE_CACHE_READ_ONLY'):
            with self.subTest(name=name), self.assertRaises(project_config.ConfigError):
                self.validate(env={name: 'x'})

    def test_steps_and_receipts_are_unchanged_by_the_table(self):
        plain, cached = sample_config(), sample_config(cache={'turbo': '2.9.12'})
        for operation in project_config.OPERATIONS:
            self.assertEqual(project_config.step_names(plain, operation), project_config.step_names(cached, operation))


class RealPipelineBase(PromoteJob):
    """`promote_green_job` for real: a reader as the project account and a writer as the cache account, joined by a pipe.

    No tests here: subclasses add them (tests/test_cache_review_fixes.py reuses this fixture)."""

    def setUp(self):
        super().setUp()
        self.worker = load_worker()
        self.worker.GATE_HOME = self.temp / 'gate'
        self.worker.configure_workspace('demo', 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        self.store = self.temp / 'store'
        self.store.mkdir(mode=0o700)
        self.job_root = self.temp / ('f' * 32)
        self.job_root.mkdir(mode=0o700)
        for name, value in (('CACHE_HOME', self.store), ('CACHE_PROFILE', PROFILE), ('REPO', self.repo),
                            ('JOB_CACHE', self.cache), ('PROJECT_HOME', self.temp), ('RUNS_ROOT', self.runs_root),
                            ('PYTHON', sys.executable)):
            setattr(self.worker, name, value)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.worker, 'drop_privileges', lambda network: []))
        stack.enter_context(patch.object(self.worker, 'drop_cache', lambda: []))
        self.manifest = {'commit': 'c' * 40, 'tree': 'd' * 40}

    def run_promote(self, seconds=1500):
        self.worker.promote_green_job(self.job_root, self.manifest, time.monotonic(), seconds)
        return sorted(str(p.relative_to(self.store)) for p in self.store.rglob('*') if p.is_file())

    def log(self):
        return (self.job_root / 'cache-promote.log').read_text()


class RealPipeline(RealPipelineBase):
    def test_a_green_jobs_executed_exit_zero_entries_are_installed_with_provenance(self):
        build = self.task(1, '@s/lib#build')
        test = self.task(2, '@s/web#test')
        failed = self.task(3, '@s/bad#build', code=1)
        replayed = self.task(4, '@s/cached#build', status='HIT')
        self.summarize()
        files = self.run_promote()
        self.assertEqual(files, sorted([f'turbo/{PROFILE}/{build}.tar.zst', f'turbo/{PROFILE}/{build}-meta.json',
                                        f'turbo/{PROFILE}/{test}.tar.zst', f'turbo/{PROFILE}/{test}-meta.json',
                                        f'evidence/{PROFILE}/{test}.json', f'evidence/{PROFILE}/{build}.json']))
        for name in (failed, replayed):
            self.assertFalse((self.store / 'turbo' / PROFILE / f'{name}.tar.zst').exists())
        evidence = json.loads((self.store / 'evidence' / PROFILE / f'{test}.json').read_text())
        self.assertEqual(evidence['origin']['job_id'], 'f' * 32)
        self.assertEqual((evidence['origin']['commit'], evidence['origin']['tree']), ('c' * 40, 'd' * 40))
        self.assertRegex(evidence['origin']['finished_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(evidence['report'], green_report())
        self.assertIn('reader exit 0, writer exit 0', self.log())

    def test_what_a_hostile_job_leaves_in_its_cache_directory_is_not_promoted(self):
        good = self.task(1, '@s/lib#build')
        self.task(2, '@s/link#build')
        self.task(3, '@s/fifo#build')
        self.task(4, '@s/huge#build')
        self.summarize()
        outside = self.temp / 'outside'
        outside.write_bytes(ZSTD + b'secret')
        (self.cache / f'{hash_of(2)}.tar.zst').unlink()
        (self.cache / f'{hash_of(2)}.tar.zst').symlink_to(outside)
        (self.cache / f'{hash_of(3)}.tar.zst').unlink()
        os.mkfifo(self.cache / f'{hash_of(3)}.tar.zst')
        with open(self.cache / f'{hash_of(4)}.tar.zst', 'wb') as huge:  # sparse: over the 256 MiB cap, no disk used
            huge.write(ZSTD)
            huge.truncate(300 << 20)
        (self.cache / f'{hash_of(9)}.tar.zst').write_bytes(ZSTD + b'not in any summary')
        self.assertEqual(self.run_promote(), sorted([f'turbo/{PROFILE}/{good}.tar.zst', f'turbo/{PROFILE}/{good}-meta.json',
                                                     f'evidence/{PROFILE}/{good}.json']))

    def test_a_writer_that_cannot_run_or_a_store_that_is_wrong_logs_and_returns_without_raising(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        self.store.chmod(0o755)  # not private to the cache account: the writer refuses
        self.assertEqual(self.run_promote(), [])
        self.assertRegex(self.log(), r'reader exit \d+, writer exit 1')
        with patch.object(self.worker.subprocess, 'Popen', side_effect=OSError('no fork')):
            self.run_promote()  # swallowed
        self.assertIn('promote failed: OSError', self.log())

    def test_a_promote_that_hangs_is_cut_off_inside_its_budget_and_leaves_no_process(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        started = time.monotonic()
        with patch.object(self.worker, 'cache_code', lambda name: 'import time\ntime.sleep(60)\n'), \
                patch.object(self.worker, 'CACHE_PROMOTE_SECONDS', 2), patch.object(self.worker, 'CACHE_PROMOTE_MIN_SECONDS', 1):
            self.run_promote()
        self.assertLess(time.monotonic() - started, 20)  # the sleeping children are killed once the budget is used up
        self.assertIn('promote failed: TimeoutExpired', self.log())

    def test_no_time_left_means_no_promote(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        self.assertEqual(self.run_promote(seconds=25), [])  # 25 s of job time minus the 10 s reserve is under the 20 s minimum
        self.assertIn('skipped: no time left', self.log())

    def test_nothing_in_the_job_log_can_leak_to_the_job(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        self.run_promote()
        for path in self.job_root.iterdir():
            self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600', path.name)


class RealServer(Timeout):
    def setUp(self):
        super().setUp()
        self.worker = load_worker()
        self.store = self.temp / 'store'
        self.directory = self.store / 'turbo' / PROFILE
        self.directory.mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        self.job_root = self.temp / ('e' * 32)
        self.job_root.mkdir(mode=0o700)
        self.name = hash_of(7)
        (self.directory / f'{self.name}.tar.zst').write_bytes(ZSTD + b'served bytes')
        (self.store / 'evidence' / PROFILE).mkdir(parents=True, mode=0o700)  # an entry is served only with its evidence
        (self.store / 'evidence' / PROFILE / f'{self.name}.json').write_text('{}')
        (self.directory / f'{self.name}-meta.json').write_text('{"duration": 4}')
        self.worker.CACHE_HOME, self.worker.CACHE_PROFILE = self.store, PROFILE
        self.worker.PYTHON = sys.executable
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.worker, 'drop_cache', lambda: []))

    def request(self, raw):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(10)
            client.connect(str(self.job_root / 'cache.sock'))
            client.sendall(raw)
            client.shutdown(socket.SHUT_WR)
            data = b''
            while True:
                block = client.recv(65536)
                if not block:
                    return data
                data += block

    def start(self):
        child = self.worker.start_cache_server(self.job_root)
        self.assertIsNotNone(child)
        self.addCleanup(self.worker.stop_cache_server, child)
        return child

    def test_the_server_answers_over_its_socket_and_is_read_only(self):
        self.start()
        status = self.request(b'GET /v8/artifacts/status HTTP/1.1\r\nHost: x\r\n\r\n')
        self.assertTrue(status.startswith(b'HTTP/1.1 200'))
        served = self.request(f'GET /v8/artifacts/{self.name}?slug=desktop-ci HTTP/1.1\r\nHost: x\r\n\r\n'.encode())
        self.assertTrue(served.startswith(b'HTTP/1.1 200') and served.endswith(ZSTD + b'served bytes'))
        for method in ('PUT', 'POST', 'DELETE', 'PATCH'):
            refused = self.request(f'{method} /v8/artifacts/{self.name} HTTP/1.1\r\nContent-Length: 4\r\n\r\nbody'.encode())
            self.assertTrue(refused.startswith(b'HTTP/1.1 405'), method)
        self.assertEqual((self.directory / f'{self.name}.tar.zst').read_bytes(), ZSTD + b'served bytes')
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), [f'{self.name}-meta.json', f'{self.name}.tar.zst'])

    def test_the_server_has_no_tcp_port_and_the_socket_is_private_to_root(self):
        self.start()
        self.assertEqual(oct((self.job_root / 'cache.sock').stat().st_mode & 0o777), '0o600')
        source = (ROOT / 'desktop_ci' / 'guest' / 'cache_server.py').read_text()
        self.assertNotRegex(source, r'AF_INET|\.bind\(|create_server|HTTPServer|socket\.create_connection')
        # the worker starts it with no network at all, as the cache account, and never as root
        text = WORKER.read_text()
        self.assertIn("['/usr/bin/unshare', '--net', '/usr/bin/setpriv'", text)
        self.assertRegex(text, r'drop_cache\(\) \+ \[PYTHON, \*ISOLATED, \'-c\', cache_code\(\'cache_server\.py\'\)')

    def test_a_server_that_does_not_answer_is_stopped_and_reported_as_none(self):
        with patch.object(self.worker, 'cache_ready', lambda path: False):
            self.assertIsNone(self.worker.start_cache_server(self.job_root))
        self.assertIn('did not answer', (self.job_root / 'cache-server.note').read_text())

    def test_a_server_that_cannot_start_never_raises(self):
        with patch.object(self.worker.subprocess, 'Popen', side_effect=OSError('no fork')):
            self.assertIsNone(self.worker.start_cache_server(self.job_root))

    def test_stopping_kills_the_server_process_group(self):
        child = self.worker.start_cache_server(self.job_root)
        self.assertIsNone(child.poll())
        self.worker.stop_cache_server(child)
        self.assertIsNotNone(child.poll())


class TrustChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-trust-')
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.worker = load_worker()
        self.worker.GATE_HOME = self.temp
        self.worker.configure_workspace('demo', 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        self.home = self.temp / 'cache' / 'demo'
        for path in (self.temp / 'cache', self.home, self.home / 'turbo', self.home / 'evidence'):
            path.mkdir(mode=0o755 if path.name == 'cache' else 0o700, exist_ok=True)
            path.chmod(0o755 if path.name == 'cache' else 0o700)
        me = os.getuid()
        self.accounts = {'cc-demo': SimpleNamespaceAccount(me, os.getgid() + 1, 'cc-demo'),
                         'ci-demo': SimpleNamespaceAccount(me + 1, os.getgid() + 2, 'ci-demo')}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.worker.pwd, 'getpwnam', lambda name: self.accounts[name]))
        stack.enter_context(patch.object(self.worker.pwd, 'getpwall', lambda: list(self.accounts.values())))
        real_lstat, parent = os.lstat, self.temp / 'cache'

        def lstat_as_root(path):
            """The cache parent is root-owned on the guest; here it is this user's, so show it as root's."""
            info = real_lstat(path)
            if str(path) == str(parent):
                fields = list(info)
                fields[4] = 0
                return os.stat_result(fields)
            return info
        stack.enter_context(patch.object(self.worker.os, 'lstat', lstat_as_root))
        stack.enter_context(patch.object(self.worker.os, 'getgrouplist', lambda name, gid: [gid]))

    def test_a_store_owned_by_the_cache_account_alone_is_accepted(self):
        self.assertEqual(self.worker.verify_cache_roots().pw_uid, os.getuid())

    def test_the_project_account_cannot_own_or_write_the_store(self):
        self.accounts['ci-demo'] = SimpleNamespaceAccount(os.getuid(), os.getgid() + 2, 'ci-demo')  # the project account owns the store
        with self.assertRaises(AssertionError):
            self.worker.verify_cache_roots()
        self.accounts['ci-demo'] = SimpleNamespaceAccount(os.getuid() + 1, os.getgid() + 2, 'ci-demo')
        self.accounts['cc-demo'] = SimpleNamespaceAccount(os.getuid() + 1, os.getgid() + 2, 'cc-demo')  # same account as the project
        with self.assertRaises(AssertionError):
            self.worker.verify_cache_roots()

    def test_a_store_that_the_cache_account_does_not_own_or_that_others_can_enter_is_refused(self):
        self.accounts['cc-demo'] = SimpleNamespaceAccount(os.getuid() + 5, os.getgid() + 5, 'cc-demo')
        with self.assertRaises(AssertionError):
            self.worker.verify_cache_roots()
        self.accounts['cc-demo'] = SimpleNamespaceAccount(os.getuid(), os.getgid() + 1, 'cc-demo')
        for path in (self.home, self.home / 'turbo', self.home / 'evidence'):
            path.chmod(0o770)
            with self.subTest(path=path.name), self.assertRaises(AssertionError):
                self.worker.verify_cache_roots()
            path.chmod(0o700)
        (self.temp / 'cache').chmod(0o777)
        with self.assertRaises(AssertionError):
            self.worker.verify_cache_roots()

    def test_a_symlinked_store_or_tree_is_refused(self):
        (self.home / 'turbo').rmdir()
        (self.home / 'turbo').symlink_to(self.temp, target_is_directory=True)
        with self.assertRaises(AssertionError):
            self.worker.verify_cache_roots()
        (self.home / 'turbo').unlink()
        (self.home / 'turbo').mkdir(mode=0o700)

    def test_a_cache_account_with_groups_or_root_ids_is_refused(self):
        with patch.object(self.worker.os, 'getgrouplist', lambda name, gid: [gid, 4242]), self.assertRaises(AssertionError):
            self.worker.cache_account()
        self.accounts['cc-demo'] = SimpleNamespaceAccount(0, 0, 'cc-demo')
        with self.assertRaises(AssertionError):
            self.worker.cache_account()

    def test_the_cache_account_runs_commands_in_an_empty_network_namespace_without_privileges(self):
        argv = self.worker.drop_cache()
        self.assertEqual(argv[:3], ['/usr/bin/unshare', '--net', '/usr/bin/setpriv'])
        for flag in ('--clear-groups', '--no-new-privs', '--bounding-set=-all'):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index('--reuid') + 1], str(os.getuid()))


class SimpleNamespaceAccount:
    def __init__(self, uid, gid, name='x', shell='/usr/sbin/nologin'):
        self.pw_uid, self.pw_gid, self.pw_name, self.pw_shell = uid, gid, name, shell


class CacheWipeCommand(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-wipe-')
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.addCleanup(os.environ.pop, 'XDG_STATE_HOME', None)
        os.environ['XDG_STATE_HOME'] = str(self.temp / 'state')
        self.sent = []

    def args(self, project='demo'):
        return argparse.Namespace(project=project, lock=[])

    def run_wipe(self, status=0, lines=('{"removed": 3}',), project='demo'):
        def transport(host, command, data, timeout, on_line=None):
            self.sent.append((command, json.loads(data) if data else None))
            return status, list(lines)
        with patch.object(remote, 'tailscale', transport), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = remote.cache_wipe(self.args(project))
        return code, out.getvalue()

    def test_it_sends_the_project_and_the_promote_code_to_the_guest_and_reports_the_count(self):
        code, out = self.run_wipe()
        self.assertEqual((code, json.loads(out)), (remote.EXIT_GREEN, {'project': 'demo', 'removed': 3}))
        request = self.sent[0][1]
        self.assertEqual(set(request), {'project', 'code'})
        self.assertEqual(request['code'], (ROOT / 'desktop_ci' / 'guest' / 'cache_promote.py').read_text())

    def test_a_failed_or_unreadable_answer_is_unavailable_never_green(self):
        for status, lines in ((75, ['{"removed": 3}']), (0, []), (0, ['not json']), (0, ['{"removed": "3"}']), (124, [])):
            with self.subTest(status=status, lines=lines):
                self.assertEqual(self.run_wipe(status, lines)[0], remote.EXIT_UNAVAILABLE)

    def test_a_bad_project_name_is_a_usage_error_and_sends_nothing(self):
        for project in ('../x', '', 'Upper', 'a' * 29, 'a/b'):
            with self.subTest(project=project), self.assertRaises(SystemExit) as raised:
                self.run_wipe(project=project)
            self.assertEqual(raised.exception.code, remote.EXIT_USAGE)
        self.assertEqual(self.sent, [])

    def test_it_takes_the_machine_lock_like_a_job_does(self):
        self.run_wipe()
        self.assertTrue((self.temp / 'state' / 'desktop-ci' / 'desktop.lock').exists())

    def test_the_root_script_takes_the_projects_admission_lock_and_runs_the_wipe_as_the_cache_account_with_no_network(self):
        compile(remote.WIPE, 'wipe', 'exec')
        script = remote.WIPE
        self.assertIn("'/var/lib/desktop-ci/admission-'+project+'.lock'", script)
        self.assertIn('LOCK_NB', script)
        self.assertIn("pwd.getpwnam('cc-'+project)", script)
        self.assertIn('is an execution account', script)  # the guest-side check, like the worker's
        self.assertIn("'/usr/bin/unshare','--net','/usr/bin/setpriv'", script)
        self.assertIn("'wipe',json.dumps({'store':store})", script)
        self.assertNotRegex(script, r'shutil|rmtree|os\.(remove|unlink|rmdir)|rm -')  # root deletes nothing itself

    def test_the_command_line_parses(self):
        parser_args = {}
        with patch.object(remote, 'cache_wipe', lambda args: parser_args.update(vars(args)) or 0):
            self.assertEqual(remote.main(['cache', 'wipe', '--project', 'mindhive']), 0)
        self.assertEqual(parser_args['project'], 'mindhive')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.main(['cache', 'wipe'])


class ProvisionCacheAdditions(unittest.TestCase):
    PROVISION = ROOT / 'guest' / 'provision.sh'

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-provision-cache-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.me = subprocess.run(['id', '-un'], capture_output=True, text=True, check=True).stdout.strip()
        self.layout = self.root / 'desktop-ci'
        self.victim = self.root / 'victim'
        self.victim.mkdir(mode=0o711)

    def bash(self, body, **env):
        return subprocess.run(['bash', '-c', f'PROVISION_LIB_ONLY=1 . {self.PROVISION}; {body}'], capture_output=True, text=True,
                              timeout=60, env={**os.environ, **env})

    def cache_layout(self, project='demo'):
        return self.bash(f'ensure_cache_layout {self.layout} {project} {self.me} {self.me}')

    def test_it_creates_the_cache_directories_private_to_the_cache_account_and_is_idempotent(self):
        for _ in range(2):
            done = self.cache_layout()
            self.assertEqual(done.returncode, 0, done.stderr)
        cache = self.layout / 'cache'
        self.assertEqual(oct(cache.stat().st_mode & 0o777), '0o755')
        for path in (cache / 'demo', cache / 'demo' / 'turbo', cache / 'demo' / 'evidence'):
            self.assertEqual(oct(path.stat().st_mode & 0o777), '0o700', str(path))
        self.assertEqual(sorted(p.name for p in (cache / 'demo').iterdir()), ['evidence', 'turbo'])
        self.assertEqual(list((cache / 'demo' / 'turbo').iterdir()), [])

    def test_a_planted_symlink_or_a_drifted_mode_is_refused_and_nothing_is_followed(self):
        self.assertEqual(self.cache_layout().returncode, 0)
        (self.layout / 'cache' / 'demo' / 'turbo').rmdir()
        (self.layout / 'cache' / 'demo' / 'turbo').symlink_to(self.victim, target_is_directory=True)
        before = (self.victim.stat().st_mode, sorted(p.name for p in self.victim.iterdir()))
        done = self.cache_layout()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('symlink', done.stderr)
        self.assertEqual((self.victim.stat().st_mode, sorted(p.name for p in self.victim.iterdir())), before)
        (self.layout / 'cache' / 'demo' / 'turbo').unlink()
        (self.layout / 'cache' / 'demo' / 'turbo').mkdir(mode=0o700)
        (self.layout / 'cache' / 'demo' / 'evidence').chmod(0o777)
        done = self.cache_layout()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('mode', done.stderr)

    def test_the_policy_gets_cache_true_only_for_a_named_project_and_is_otherwise_the_legacy_text(self):
        mindhive = '{"persistent_ports": [5450, 6335, 6336], "postgres_majors": []}'
        argus = '{"persistent_ports": [], "postgres_majors": []}'
        for project, base in (('mindhive', mindhive), ('argus', argus)):
            plain = self.bash(f"policy_text {project} '{base}'")
            self.assertEqual(plain.stdout, base)  # no CACHE_PROJECTS: byte for byte
        named = self.bash(f"policy_text mindhive '{mindhive}'", CACHE_PROJECTS='mindhive')
        self.assertEqual(json.loads(named.stdout), {'persistent_ports': [5450, 6335, 6336], 'postgres_majors': [], 'cache': True})
        other = self.bash(f"policy_text argus '{argus}'", CACHE_PROJECTS='mindhive')
        self.assertEqual(other.stdout, argus)  # argus did not opt in: its policy is untouched
        prefix = self.bash(f"policy_text mind '{mindhive}'", CACHE_PROJECTS='mindhive')
        self.assertEqual(prefix.stdout, mindhive)  # a name is matched whole, not by prefix

    def test_the_cache_account_is_created_without_shell_groups_or_home_and_only_for_named_projects(self):
        script = self.PROVISION.read_text()
        block = script[script.index('ensure_cache_account() {'):script.index('in_list() {')]
        self.assertIn('--shell /usr/sbin/nologin', block)
        self.assertIn('--no-create-home', block)
        self.assertIn('--system --user-group', block)
        self.assertNotRegex(block, r'usermod|gpasswd|adduser|useradd [^\n]*(-G|--groups)|\bsudo\b|chown|chmod')
        self.assertIn('supplementary groups', block)
        self.assertIn('MAX_CACHE_PROJECT', block)
        self.assertEqual(self.bash('echo "[$CACHE_PROJECTS]"').stdout.strip(), '[]')  # the default names nobody

    def test_the_cache_account_is_cc_plus_the_project_name_and_fits_a_linux_user_name(self):
        self.assertEqual(self.bash('echo $MAX_CACHE_PROJECT').stdout.strip(), str(project_config.MAX_CACHE_PROJECT))
        self.assertLessEqual(len(project_config.CACHE_PREFIX) + project_config.MAX_CACHE_PROJECT, 32)

    def test_the_store_is_made_for_the_cache_user_and_never_for_the_project_user(self):
        script = self.PROVISION.read_text()
        loop = script[script.index('for project in $CACHE_PROJECTS'):script.index('# What each project may ask')]
        self.assertIn('ensure_cache_account "$project"', loop)
        self.assertIn('ensure_cache_layout "$ROOT" "$project" "cc-$project" root', loop)
        self.assertLess(loop.index('ensure_cache_account'), loop.index('ensure_cache_layout'))
        self.assertEqual(script.count('ensure_cache_layout "$ROOT"'), 1)  # the only caller


if __name__ == '__main__':
    unittest.main()
