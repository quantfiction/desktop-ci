"""The addresses a job must prove it cannot reach come from the caller's private config: without them no job is sent
or run, one that can be reached fails the job, and no receipt, log, error message or ledger shows one."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desktop_ci import nightly, remote
from tests import inert_harness
from tests.helpers import ROOT, load_worker
from tests.test_receipt_v4_controller import Drive

PROOF = ROOT / 'desktop_ci' / 'guest' / 'network_proof.py'
WORKER = ROOT / 'desktop_ci' / 'guest' / 'worker.py'
# Addresses that occur nowhere else, so finding one anywhere means it leaked from the list.
SECRET = [['192.0.2.213', 2213], ['198.51.100.217', 2217], ['2001:db8::219', 2219]]


def assert_absent(case, text, where):
    for address, _ in SECRET:
        case.assertNotIn(address, text, f'an address is in {where}')


class TheControllerRefusesAJobWithoutTheList(unittest.TestCase):
    def setUp(self):
        self.drive = Drive(self)

    def config_file(self, text):
        path = self.drive.root / 'config' / 'desktop-ci' / 'config.toml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def refused(self, pattern, env=None):
        done = self.drive.run(env={'DESKTOP_CI_UNREACHABLE': '', **(env or {})})
        self.assertEqual((done.exit, done.requests), (remote.EXIT_USAGE, []), done.stderr)  # nothing reached the desktop
        self.assertRegex(done.stderr, pattern)
        assert_absent(self, done.stderr, 'the refusal')

    def test_a_missing_list_is_refused(self):
        self.refused(r'set unreachable = ')

    def test_an_empty_list_is_refused_from_the_file_and_from_the_environment(self):
        self.config_file('unreachable = []\n')
        self.refused(r'a list of 1 to 16')
        self.refused(r'a list of 1 to 16', {'DESKTOP_CI_UNREACHABLE': '[]'})

    def test_a_malformed_list_is_refused_without_showing_an_entry(self):
        address, port = SECRET[0]
        for name, value in (('a name, which would count as blocked without DNS', [['host.example', 22]]),
                            ('a port out of range', [[address, 70000]]), ('a port as text', [[address, str(port)]]),
                            ('a bare address', [address]), ('twice', [[address, port], [address, port]]),
                            ('a trailing character', [[address + 'x', port]]),
                            ('a zone suffix', [[SECRET[2][0] + '%no-such-interface', port]])):
            with self.subTest(name):
                self.refused(r'unreachable', {'DESKTOP_CI_UNREACHABLE': json.dumps(value)})
        self.refused(r'not valid JSON', {'DESKTOP_CI_UNREACHABLE': f'[["{address}", {port}]'})

    def test_the_list_in_the_config_file_is_what_the_job_carries(self):
        self.config_file(f'unreachable = {json.dumps(SECRET)}\n')
        done = self.drive.run(env={'DESKTOP_CI_UNREACHABLE': ''})
        self.assertEqual((done.exit, done.requests[0]['unreachable']), (remote.EXIT_GREEN, SECRET), done.stderr)

    def test_the_nightly_is_refused_before_its_ledger_and_the_desktop(self):
        argv = ['--repo', str(self.drive.repo), '--branch', 'develop', '--project', 'mindhive',
                '--require', str(self.drive.required), '--between', '00:00-23:59']
        err = io.StringIO()
        env = {'XDG_STATE_HOME': str(self.drive.root / 'state'), 'XDG_CONFIG_HOME': str(self.drive.root / 'config'),
               'DESKTOP_CI_UNREACHABLE': ''}
        with patch.dict(os.environ, env), patch.object(remote, 'tailscale', lambda *a, **k: self.fail('contacted the desktop')), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            nightly.main(argv)
        self.assertEqual(raised.exception.code, remote.EXIT_USAGE)
        self.assertRegex(err.getvalue(), r'set unreachable = ')
        self.assertFalse((self.drive.root / 'state').exists())


class TheGuest(unittest.TestCase):
    def admit(self, request_fields):
        """Run the real load() on a job directory, faking only what needs the root account of the guest. Stops at the
        config validation that follows the admission checks, so reaching it means the request was admitted."""
        class Admitted(Exception):
            pass

        def admitted(raw):
            raise Admitted

        worker = load_worker()
        with tempfile.TemporaryDirectory(prefix='desktop-admission-') as scratch:
            root = Path(scratch) / ('c' * 32)
            root.mkdir()
            root.chmod(0o700)
            runner = '00000000-0000-4000-8000-000000000002'
            request = {'job_id': root.name, 'nonce': 'b' * 64, 'hostname': 'scripted', 'runner_id': runner,
                       'config': {}, **request_fields}
            (root / 'request.json').write_text(json.dumps(request))
            system = {'/etc/os-release': 'ID=ubuntu\nVERSION_ID="24.04"\n', '/etc/hostname': 'scripted\n',
                      '/sys/class/dmi/id/product_uuid': runner + '\n'}
            read_text, stat_of = Path.read_text, Path.stat

            def fake_read(path, *args, **kwargs):
                return system[str(path)] if str(path) in system else read_text(path, *args, **kwargs)

            def fake_stat(path, **kwargs):
                found = stat_of(path, **kwargs)
                return SimpleNamespace(st_uid=0, st_mode=found.st_mode) if path == root else found

            with patch.object(os, 'getuid', lambda: 0), patch.object(Path, 'read_text', fake_read), \
                    patch.object(Path, 'stat', fake_stat), patch.object(worker, 'JOB_ROOT', root.parent), \
                    patch.dict(worker.PROFILE, {'architecture': os.uname().machine}), \
                    patch.object(worker.ci_config, 'validate', admitted):
                try:
                    worker.load(root)
                except Admitted:
                    return True

    def test_a_request_without_the_list_is_refused(self):
        for name, fields in (('missing', {}), ('empty', {'unreachable': []}),
                             ('not addresses', {'unreachable': [['host.example', 22]]})):
            with self.subTest(name), self.assertRaisesRegex(AssertionError, 'unreachable'):
                self.admit(fields)
        self.assertTrue(self.admit({'unreachable': SECRET}))

    def test_a_module_in_the_checkout_is_not_imported_by_the_proof(self):
        with tempfile.TemporaryDirectory(prefix='desktop-proof-') as scratch:
            trace = inert_harness.run_job(WORKER, inert_harness.scenarios()['preflight-census-green'], scratch,
                                          name='isolated_worker')
            command = next(event[2] for event in trace['events'] if event[:2] == ['step', 'network-proof'])
            checkout = Path(scratch) / 'checkout'
            checkout.mkdir()
            marker = Path(scratch) / 'imported'
            (checkout / 'socket.py').write_text(f'open({str(marker)!r}, "w").close()\nraise SystemExit(3)\n')
            # The worker's own flags on the real proof. Without DESKTOP_CI_PROOF it stops before any connection.
            done = subprocess.run([sys.executable, *command[1:-1], PROOF.read_text()], cwd=checkout,
                                  env={'PATH': os.environ['PATH']}, capture_output=True, text=True, timeout=30)
            self.assertFalse(marker.exists(), 'the proof imported a module from the checkout')
            self.assertIn('File "<string>"', done.stderr)  # the proof itself ran, past its imports

    def proof(self, reachable=(), unresolvable=()):
        """Run the real network_proof.py with every connection faked: only REACHABLE answers."""
        def connect(address, timeout=None):
            if list(address) in [list(item) for item in reachable]:
                return io.BytesIO()  # stands for a socket: it can be closed
            if list(address) in [list(item) for item in unresolvable]:
                raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
            raise ConnectionRefusedError

        class Docker:
            def __init__(self, *args):
                pass

            def connect(self, path):
                raise PermissionError

            def close(self):
                pass

        def status(path, *args, **kwargs):
            assert path == '/proc/self/status'
            return io.StringIO('NoNewPrivs:\t1\nCapEff:\t0000000000000000\n')

        out = io.StringIO()
        spec = {'tcp': [], 'http': [], 'pg_runner': None, 'unreachable': SECRET}
        with patch.dict(os.environ, {'DESKTOP_CI_PROOF': json.dumps(spec)}), patch.object(os, 'geteuid', lambda: 1000), \
                patch.object(os, 'getgroups', lambda: []), patch.object(socket, 'create_connection', connect), \
                patch.object(socket, 'socket', Docker), contextlib.redirect_stdout(out):
            exec(compile(PROOF.read_text(), 'network_proof.py', 'exec'), {'open': status})
        return out.getvalue()

    def test_the_proof_tests_every_listed_address_besides_the_fixed_ones(self):
        output = self.proof()
        self.assertEqual(json.loads(output)['blockedTargets'], load_worker().FIXED_BLOCKED_TARGETS + len(SECRET))
        assert_absent(self, output, 'the proof log')

    def test_a_listed_address_that_can_be_reached_fails_the_proof(self):
        for entry in SECRET:
            with self.subTest(entry=SECRET.index(entry)):
                with self.assertRaises(RuntimeError) as raised:
                    self.proof(reachable=[entry])
                assert_absent(self, str(raised.exception), 'the failure')

    def test_a_target_that_cannot_be_resolved_fails_the_proof(self):
        with self.assertRaises(socket.gaierror) as raised:
            self.proof(unresolvable=[SECRET[2]])
        assert_absent(self, str(raised.exception), 'the failure')


class NoAddressIsKept(unittest.TestCase):
    def test_the_controller_shows_one_only_in_the_request(self):
        drive = Drive(self)
        done = drive.run(env={'DESKTOP_CI_UNREACHABLE': json.dumps(SECRET)})
        self.assertEqual(done.exit, remote.EXIT_GREEN, done.stderr)
        self.assertEqual(done.requests[0]['unreachable'], SECRET)
        assert_absent(self, done.stderr, 'the controller log')
        assert_absent(self, json.dumps(done.result), 'the receipt')
        kept = [path for path in (drive.root / 'state').rglob('*') if path.is_file()]
        self.assertTrue(any('ledger' in str(path) for path in kept))
        for path in kept:
            assert_absent(self, path.read_text(), f'{path.name} in the state directory')
        assert_absent(self, json.dumps({k: v for k, v in done.requests[0].items() if k != 'unreachable'}),
                      'another part of the request')

    def test_the_guest_shows_one_only_to_the_proof_step(self):
        for scenario in ('preflight-census-green', 'preflight-census-red'):
            with self.subTest(scenario), tempfile.TemporaryDirectory(prefix='desktop-unreachable-') as scratch:
                trace = inert_harness.run_job(WORKER, {**inert_harness.scenarios()[scenario], 'unreachable': SECRET},
                                              scratch, name='unreachable_worker')
                for path in Path(scratch).rglob('*'):
                    if path.is_file():
                        assert_absent(self, path.read_text(), f'{path.name} on the guest')
                proofs = [e for e in trace['events'] if e[:2] == ['step', 'network-proof']]
                self.assertEqual(json.loads(proofs[0][3]['DESKTOP_CI_PROOF'])['unreachable'], SECRET)
                trace['events'].remove(proofs[0])
                assert_absent(self, json.dumps(trace), 'the trace of the job')


if __name__ == '__main__':
    unittest.main()
