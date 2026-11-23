"""The read-only Turbo cache server: it serves reads, refuses everything else, and survives whatever it is sent."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.helpers import ROOT, load_module

SERVER = ROOT / 'desktop_ci' / 'guest' / 'cache_server.py'
PROFILE = 'a1b2c3d4e5f60718'
HASH = '0123456789abcdef'
OTHER = 'fedcba9876543210'
BODY = b'\x28\xb5\x2f\xfd' + b'archive bytes ' * 100


def snapshot(root):
    """Every path below ROOT with its type, size and content: a change to any of it shows."""
    state = {}
    for path in sorted(Path(root).rglob('*')):
        info = path.lstat()
        state[str(path)] = (oct(info.st_mode), info.st_size, path.read_bytes() if path.is_file() and not path.is_symlink() else None)
    return state


class ServerCase(unittest.TestCase):
    """A real server on a real unix socket, in a thread, over a store in a temporary directory."""

    def setUp(self):
        self.module = load_module('cache_server_under_test', SERVER)
        temp = tempfile.TemporaryDirectory(prefix='desktop-cache-server-')
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.store = self.temp / 'store'
        self.dir = self.store / 'turbo' / PROFILE
        self.dir.mkdir(parents=True)
        (self.dir / f'{HASH}.tar.zst').write_bytes(BODY)
        (self.dir / f'{HASH}-meta.json').write_text(json.dumps({'hash': HASH, 'duration': 1234}))
        self.evidence = self.store / 'evidence' / PROFILE  # an entry is served only with its evidence
        self.evidence.mkdir(parents=True)
        (self.evidence / f'{HASH}.json').write_text('{}')
        self.path = str(self.temp / 's.sock')
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(64)
        self.server = self.module.Server(self.listener, str(self.store), PROFILE)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def ask(self, raw, timeout=5):
        """Send RAW, read until the server closes; returns (status line, headers dict, body)."""
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(timeout)
        conn.connect(self.path)
        try:
            conn.sendall(raw)
            conn.shutdown(socket.SHUT_WR)  # the client is done sending; a half-finished request then ends at once
            data = b''
            while True:
                block = conn.recv(65536)
                if not block:
                    break
                data += block
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            conn.close()
        head, _, body = data.partition(b'\r\n\r\n')
        lines = head.decode('latin-1').split('\r\n')
        headers = {k.lower(): v for k, v in (line.split(': ', 1) for line in lines[1:] if ': ' in line)}
        return lines[0], headers, body

    def get(self, target, method='GET'):
        return self.ask(f'{method} {target} HTTP/1.1\r\nHost: x\r\n\r\n'.encode())

    def alive(self):
        line, _, body = self.get('/v8/artifacts/status')
        self.assertEqual((line, body), ('HTTP/1.1 200 OK', b'{"status":"enabled"}'))


class Serving(ServerCase):
    def test_status_get_and_head(self):
        line, headers, body = self.get('/v8/artifacts/status')
        self.assertEqual((line, body), ('HTTP/1.1 200 OK', b'{"status":"enabled"}'))
        self.assertEqual(headers['content-length'], str(len(body)))
        line, headers, body = self.get('/v8/artifacts/status', 'HEAD')
        self.assertEqual((line, body, headers['content-length']), ('HTTP/1.1 200 OK', b'', '20'))

    def test_an_archive_is_served_whole_with_its_duration(self):
        line, headers, body = self.get(f'/v8/artifacts/{HASH}')
        self.assertEqual(line, 'HTTP/1.1 200 OK')
        self.assertEqual(body, BODY)
        self.assertEqual(headers['content-length'], str(len(BODY)))
        self.assertEqual(headers['x-artifact-duration'], '1234')
        self.assertEqual(headers['content-type'], 'application/octet-stream')

    def test_a_query_string_is_ignored_as_turbo_sends_team_parameters(self):
        line, _, body = self.get(f'/v8/artifacts/{HASH}?teamId=team_x&slug=desktop-ci')
        self.assertEqual((line, body), ('HTTP/1.1 200 OK', BODY))

    def test_head_has_the_headers_and_no_body(self):
        line, headers, body = self.get(f'/v8/artifacts/{HASH}', 'HEAD')
        self.assertEqual((line, body, headers['content-length']), ('HTTP/1.1 200 OK', b'', str(len(BODY))))

    def test_a_missing_hash_is_404(self):
        self.assertEqual(self.get(f'/v8/artifacts/{OTHER}')[0], 'HTTP/1.1 404 Not Found')

    def test_an_archive_without_meta_is_served_without_a_duration(self):
        (self.dir / f'{HASH}-meta.json').unlink()
        line, headers, body = self.get(f'/v8/artifacts/{HASH}')
        self.assertEqual((line, body), ('HTTP/1.1 200 OK', BODY))
        self.assertNotIn('x-artifact-duration', headers)

    def test_a_bad_meta_never_stops_the_archive(self):
        for meta in ('not json', json.dumps({'duration': -1}), json.dumps({'duration': 'x'}), json.dumps([1]),
                     'x' * 10000):
            with self.subTest(meta=meta[:20]):
                (self.dir / f'{HASH}-meta.json').write_text(meta)
                line, headers, body = self.get(f'/v8/artifacts/{HASH}')
                self.assertEqual((line, body), ('HTTP/1.1 200 OK', BODY))
                self.assertNotIn('x-artifact-duration', headers)

    def test_other_profiles_are_never_served(self):
        other = self.store / 'turbo' / 'ffffffffffffffff'
        other.mkdir()
        (other / f'{OTHER}.tar.zst').write_bytes(BODY)
        (self.store / 'evidence' / 'ffffffffffffffff').mkdir()
        (self.store / 'evidence' / 'ffffffffffffffff' / f'{OTHER}.json').write_text('{}')  # complete, in ANOTHER profile
        self.assertEqual(self.get(f'/v8/artifacts/{OTHER}')[0], 'HTTP/1.1 404 Not Found')

    def test_the_only_change_is_the_hit_time_on_a_get_of_an_archive(self):
        archive = self.dir / f'{HASH}.tar.zst'
        old = time.time() - 30 * 86400
        os.utime(archive, (old, old))
        before = snapshot(self.store)
        self.get(f'/v8/artifacts/{HASH}', 'HEAD')
        self.get('/v8/artifacts/status')
        self.get(f'/v8/artifacts/{OTHER}')
        self.assertEqual(snapshot(self.store), before)
        self.assertEqual(int(archive.stat().st_mtime), int(old))  # a HEAD is not a hit
        self.get(f'/v8/artifacts/{HASH}')
        self.assertGreater(archive.stat().st_mtime, old + 86400)  # a GET is
        self.assertEqual(archive.read_bytes(), BODY)


class Refusing(ServerCase):
    METHODS = ('PUT', 'POST', 'DELETE', 'PATCH', 'OPTIONS', 'TRACE', 'CONNECT', 'PROPFIND', 'MKCOL', 'GETX')

    def test_every_method_but_get_and_head_is_refused_and_changes_nothing(self):
        before = snapshot(self.store)
        for method in self.METHODS:
            for target in (f'/v8/artifacts/{OTHER}', f'/v8/artifacts/{HASH}', '/v8/artifacts/status', '/v8/artifacts',
                           '/v8/artifacts/events', '/', '/v8/artifacts/%s' % ('../' * 3 + 'etc/passwd')):
                with self.subTest(method=method, target=target):
                    raw = (f'{method} {target} HTTP/1.1\r\nHost: x\r\nContent-Length: 11\r\n\r\nhello world').encode()
                    line, headers, body = self.ask(raw)
                    self.assertEqual(line, 'HTTP/1.1 405 Method Not Allowed')
                    self.assertEqual(headers['allow'], 'GET, HEAD')
        self.assertEqual(snapshot(self.store), before)
        self.alive()

    def test_a_put_of_a_new_hash_creates_nothing_and_does_not_replace_an_entry(self):
        for target in (OTHER, HASH):
            self.ask(f'PUT /v8/artifacts/{target} HTTP/1.1\r\nContent-Length: 4\r\nx-artifact-duration: 5\r\n\r\nEVIL'.encode())
        self.assertFalse((self.dir / f'{OTHER}.tar.zst').exists())
        self.assertEqual((self.dir / f'{HASH}.tar.zst').read_bytes(), BODY)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith('.')], [])

    def test_paths_that_are_not_exactly_a_hash_are_not_found(self):
        for tail in ('../' * 4 + 'etc/passwd', '..%2f..%2fetc%2fpasswd', '%2e%2e/%2e%2e', HASH.upper(), HASH[:-1], HASH + '0',
                     HASH + '.tar.zst', HASH + '/', HASH + '/x', '', 'status/x', 'STATUS', ' ' + HASH, HASH + '%00',
                     f'{HASH}-meta.json', '.' + HASH[1:], '0' * 15 + 'g', 'x' * 400):
            with self.subTest(tail=tail[:30]):
                self.assertIn(self.get('/v8/artifacts/' + tail)[0].split(' ')[1], ('404', '400'))  # a space is a bad request line
        for target in ('/', '/v8', '/v8/artifacts', '//v8/artifacts/status', f'http://x/v8/artifacts/{HASH}', '*',
                       f'/v9/artifacts/{HASH}', f'/v8/artifacts/{HASH}#x'):
            with self.subTest(target=target):
                self.assertEqual(self.get(target)[0].split(' ')[1], '404')
        self.alive()

    def test_a_symlink_a_fifo_a_directory_or_an_oversize_file_is_not_served(self):
        outside = self.temp / 'outside'
        outside.write_bytes(b'SECRET')
        (self.dir / f'{OTHER}.tar.zst').symlink_to(outside)
        fifo_hash = '1111111111111111'
        os.mkfifo(self.dir / f'{fifo_hash}.tar.zst')
        dir_hash = '2222222222222222'
        (self.dir / f'{dir_hash}.tar.zst').mkdir()
        big_hash = '3333333333333333'
        (self.dir / f'{big_hash}.tar.zst').write_bytes(b'x' * 2000)
        for name in (OTHER, fifo_hash, dir_hash, big_hash):
            (self.evidence / f'{name}.json').write_text('{}')  # each has its evidence: the file itself is what is refused
        with patch.object(self.module, 'MAX_ARTIFACT', 1000):
            for name in (OTHER, fifo_hash, dir_hash, big_hash):
                with self.subTest(name=name):
                    self.assertEqual(self.get(f'/v8/artifacts/{name}')[0], 'HTTP/1.1 404 Not Found')
        self.alive()

    def test_a_symlinked_store_directory_serves_nothing(self):
        real = self.temp / 'real'
        self.dir.rename(real)
        self.dir.symlink_to(real, target_is_directory=True)
        self.assertEqual(self.get(f'/v8/artifacts/{HASH}')[0], 'HTTP/1.1 404 Not Found')
        self.alive()  # the status stays up; only the artifacts are unreachable


class Hostile(ServerCase):
    def test_malformed_and_oversize_requests_get_an_error_or_a_close_and_the_server_lives(self):
        junk = [b'', b'\r\n\r\n', b'\x00' * 100 + b'\r\n\r\n', os.urandom(3000) + b'\r\n\r\n', b'GET\r\n\r\n',
                b'GET / HTTP/9.9\r\n\r\n', b'GET /v8/artifacts/status\r\n\r\n', b'get /v8/artifacts/status HTTP/1.1\r\n\r\n',
                b'GET  /v8/artifacts/status HTTP/1.1\r\n\r\n', b'GET /\xff\xfe HTTP/1.1\r\n\r\n',
                b'GET /' + b'a' * 100000 + b' HTTP/1.1\r\n\r\n',
                b'GET / HTTP/1.1\r\n' + b'X: y\r\n' * 5000 + b'\r\n',
                b'GET / HTTP/1.1\r\n' + b'X: y\r\n' * 100 + b'\r\n',
                b'GET /v8/artifacts/status HTTP/1.1\r\nHost: x',  # never finishes: the client then closes
                b'GET /v8/artifacts/status HTTP/1.1\n\n', b'GET /v8/artifacts/status HTTP/1.0\r\n\r\n',
                b'POST /v8/artifacts HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n',
                b'\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03' + os.urandom(100)]  # a TLS hello
        for raw in junk:
            with self.subTest(raw=raw[:30]):
                line, _, _ = self.ask(raw)
                self.assertTrue(line == '' or line.split(' ')[1] in ('200', '400', '404', '405', '414', '431'), line)
        self.alive()

    def test_a_client_that_connects_and_says_nothing_cannot_hold_the_server(self):
        idle = []
        for _ in range(5):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.connect(self.path)
            idle.append(conn)
        self.alive()
        for conn in idle:
            conn.close()

    def test_a_trickling_client_is_cut_off_at_the_deadline(self):
        with patch.object(self.module, 'HEAD_SECONDS', 0.3):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(5)
            conn.connect(self.path)
            began = time.monotonic()
            try:
                for byte in b'GET /v8/artifacts/status HTTP/1.1\r\n':
                    conn.sendall(bytes([byte]))
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.assertEqual(conn.recv(10), b'')  # closed on us, never answered
            self.assertLess(time.monotonic() - began, 3)
            conn.close()
        self.alive()

    def test_many_concurrent_clients_beyond_the_cap_are_refused_not_queued_forever(self):
        with patch.object(self.module, 'HEAD_SECONDS', 2):
            self.server.slots = threading.BoundedSemaphore(2)
            held = []
            for _ in range(2):
                conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                conn.connect(self.path)
                held.append(conn)
            time.sleep(0.3)
            line, _, _ = self.get('/v8/artifacts/status')
            self.assertEqual(line, 'HTTP/1.1 503 Service Unavailable')
            for conn in held:
                conn.close()
            time.sleep(0.2)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.get('/v8/artifacts/status')[0] == 'HTTP/1.1 200 OK':
                    break
                time.sleep(0.1)
            self.alive()

    def test_a_client_that_leaves_mid_body_does_not_break_anything(self):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(self.path)
        conn.sendall(f'GET /v8/artifacts/{HASH} HTTP/1.1\r\n\r\n'.encode())
        conn.close()  # before reading a byte
        self.alive()

    def test_a_handler_that_raises_is_swallowed(self):
        with patch.object(self.module, 'serve', side_effect=RuntimeError('boom')):
            self.assertEqual(self.ask(b'GET / HTTP/1.1\r\n\r\n')[0], '')
        self.alive()


class AsTheWorkerRunsIt(unittest.TestCase):
    """The file is run as the worker runs it: `python3 -B -c <text> <json>` with the listening socket inherited."""

    @staticmethod
    def reap(child):
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdout.close()
        child.stderr.close()

    def test_it_serves_over_the_inherited_socket_opens_no_tcp_socket_and_stops_on_sigterm(self):
        with tempfile.TemporaryDirectory(prefix='desktop-cache-proc-') as temp:
            temp = Path(temp)
            store = temp / 'store'
            (store / 'turbo' / PROFILE).mkdir(parents=True)
            (store / 'turbo' / PROFILE / f'{HASH}.tar.zst').write_bytes(BODY)
            (store / 'evidence' / PROFILE).mkdir(parents=True)
            (store / 'evidence' / PROFILE / f'{HASH}.json').write_text('{}')
            path = temp / 'job.sock'
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.listen(8)
            child = subprocess.Popen([sys.executable, '-B', '-c', SERVER.read_text(),
                                      json.dumps({'fd': listener.fileno(), 'store': str(store), 'profile': PROFILE})],
                                     pass_fds=(listener.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd='/', env={'PATH': '/usr/bin:/bin'})
            self.addCleanup(self.reap, child)
            listener.close()  # the parent keeps nothing open; the child owns the listening socket
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(10)
            conn.connect(str(path))
            conn.sendall(f'GET /v8/artifacts/{HASH} HTTP/1.1\r\n\r\n'.encode())
            data = b''
            while chunk := conn.recv(65536):
                data += chunk
            conn.close()
            self.assertTrue(data.startswith(b'HTTP/1.1 200 OK') and data.endswith(BODY))
            tables = ''.join(Path(f'/proc/{child.pid}/net/{name}').read_text() for name in ('tcp', 'tcp6', 'udp', 'udp6', 'raw', 'raw6'))
            inodes = []
            for fd in os.listdir(f'/proc/{child.pid}/fd'):
                target = os.readlink(f'/proc/{child.pid}/fd/{fd}')
                if target.startswith('socket:['):
                    inodes.append(target[8:-1])
            self.assertTrue(inodes)  # it does hold the unix listener
            for inode in inodes:
                self.assertNotRegex(tables, rf'\s{inode}\s*$|\s{inode}\s', f'socket {inode} is in a network table')
            child.send_signal(signal.SIGTERM)
            self.assertEqual(child.wait(timeout=10), -signal.SIGTERM)

    def test_bad_arguments_exit_without_serving(self):
        for spec in ('{"fd": 3, "store": "relative", "profile": "%s"}' % PROFILE,
                     '{"fd": 3, "store": "/x", "profile": "nothex"}', 'not json', '{}'):
            with self.subTest(spec=spec):
                done = subprocess.run([sys.executable, '-B', '-c', SERVER.read_text(), spec], capture_output=True,
                                      timeout=20, check=False)
                self.assertNotEqual(done.returncode, 0)

    def test_the_module_opens_no_inet_socket_in_its_source(self):
        text = SERVER.read_text()
        for needle in ('AF_INET', 'create_server', 'create_connection', 'HTTPServer', 'urllib', 'http.client'):
            self.assertNotIn(needle, text)

    def test_the_module_never_writes_a_file(self):
        text = SERVER.read_text()
        for needle in ('O_WRONLY', 'O_RDWR', 'O_CREAT', "'w'", "'wb'", "'a'", 'os.rename', 'os.unlink', 'os.remove',
                       'os.mkdir', 'os.rmdir', 'shutil', 'os.write', 'os.chmod', 'os.chown', 'write_text', 'write_bytes'):
            self.assertNotIn(needle, text)
        self.assertEqual(text.count('os.utime('), 1)  # the one thing it changes: the hit time


if __name__ == '__main__':
    unittest.main()
