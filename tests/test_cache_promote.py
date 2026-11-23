"""Promote a green job's Turbo entries: what the reader lists, what the writer installs, eviction and wipe."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.helpers import ROOT, load_module

PROMOTE = ROOT / 'desktop_ci' / 'guest' / 'cache_promote.py'
SERVER = ROOT / 'desktop_ci' / 'guest' / 'cache_server.py'
PROFILE = 'a1b2c3d4e5f60718'
ZSTD = b'\x28\xb5\x2f\xfd'
JOB = 'a' * 32
COMMIT, TREE = 'c' * 40, 'd' * 40
ORIGIN = {'job_id': JOB, 'commit': COMMIT, 'tree': TREE, 'finished_at': '2026-11-16T12:00:00Z'}
RUNS_ROOT = '/tmp/preflight-runs'


def green_report(passed=2):
    return {'success': True, 'numPassedTests': passed, 'numFailedTests': 0, 'numPendingTests': 0, 'numTodoTests': 0,
            'numTotalTests': passed, 'numFailedTestSuites': 0,
            'testResults': [{'name': '/repo/x.test.ts', 'status': 'passed',
                             'assertionResults': [{'status': 'passed'} for _ in range(passed)]}]}


def hash_of(number):
    return f'{number:016x}'


class Timeout(unittest.TestCase):
    """A refusal that blocks (a FIFO opened for reading) must fail the test, not hang the suite."""

    def setUp(self):
        self.promote = load_module('cache_promote_under_test', PROMOTE)
        signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(AssertionError('blocked: a FIFO was waited on')))
        signal.alarm(60)
        self.addCleanup(signal.alarm, 0)
        temp = tempfile.TemporaryDirectory(prefix='desktop-promote-')
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)


class Job(Timeout):
    """A finished job: a checkout with Turbo run summaries and history, the job's Turbo cache directory, Vitest reports."""

    def setUp(self):
        super().setUp()
        self.repo = self.temp / 'repo'
        (self.repo / '.turbo' / 'runs').mkdir(parents=True)
        self.cache = self.temp / 'turbo-job'
        self.cache.mkdir()
        self.runs_root = str(self.temp / 'preflight-runs')
        self.vitest = Path(self.runs_root) / '20261116T120000Z-1' / 'vitest'
        self.vitest.mkdir(parents=True)
        self.tasks = []
        self.summaries = 0
        self.history()

    def history(self, log_dir=...):
        log_dir = str(self.vitest.parent) if log_dir is ... else log_dir
        rows = [{'only': 'lint'}, {'only': 'typecheck'}, {'only': 'test', 'log_dir': log_dir}]
        (self.repo / '.preflight-history.jsonl').write_text('\n'.join(json.dumps(row) for row in rows) + '\n')

    def task(self, number, task_id, status='MISS', code=0, archive=True, meta=True, report='auto', write=True):
        """A summary task, plus its files in the job's cache and (for a test task) its Vitest report."""
        name = hash_of(number)
        entry = {'taskId': task_id, 'hash': name, 'cache': {'status': status}}
        if code is not ...:
            entry['execution'] = {'startTime': 1, 'endTime': 2, 'exitCode': code}
        self.tasks.append(entry)
        if write:
            if archive:
                (self.cache / f'{name}.tar.zst').write_bytes(ZSTD + f'archive of {task_id}'.encode())
            if meta:
                (self.cache / f'{name}-meta.json').write_text(json.dumps({'hash': name, 'duration': 5, 'sha': None}))
            if report == 'auto' and '#test' in task_id:
                report = green_report()
            if isinstance(report, dict):
                (self.vitest / (task_id.replace('/', '+') + '.json')).write_text(json.dumps(report))
        return name

    def summarize(self, tasks=None, name=None):
        self.summaries += 1
        name = name or f'3MC9ws6wXH2pmn5o5VOdN5qp{self.summaries:02d}.json'
        (self.repo / '.turbo' / 'runs' / name).write_text(json.dumps({'tasks': self.tasks if tasks is None else tasks}))

    def spec(self, **extra):
        return {'repo': str(self.repo), 'job_cache': str(self.cache), 'runs_root': self.runs_root, 'green': True, **extra}

    def read(self, **extra):
        out = io.BytesIO()
        summary = self.promote.reader(self.spec(**extra), out)
        return out.getvalue(), summary

    def records(self, **extra):
        data, summary = self.read(**extra)
        lines, records, rest = data.split(b'\n'), [], data
        rest = rest[len(self.promote.MAGIC_LINE):]
        while rest:
            line, _, rest = rest.partition(b'\n')
            header = json.loads(line)
            if header['kind'] != 'end':
                rest = rest[header['size']:]
            records.append(header)
        return [(h['kind'], h.get('hash')) for h in records], summary


class ReaderSelects(Job):
    def test_it_lists_executed_exit_zero_entries_and_a_test_tasks_report_first(self):
        build = self.task(1, '@s/lib#build')
        test = self.task(2, '@s/web#test')
        self.summarize()
        records, summary = self.records()
        self.assertEqual(records, [('report', test), ('meta', test), ('archive', test),
                                   ('meta', build), ('archive', build), ('end', None)] if test < build else
                         [('meta', build), ('archive', build), ('report', test), ('meta', test), ('archive', test), ('end', None)])
        self.assertEqual((summary['candidates'], summary['emitted']), (2, 2))

    def test_a_job_that_is_not_green_promotes_nothing_whatever_it_holds(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        for green in (False, None, 1, 'yes'):
            with self.subTest(green=green):
                records, summary = self.records(green=green)
                self.assertEqual(records, [('end', None)])
                self.assertEqual(summary['emitted'], 0)

    def test_failed_cancelled_unknown_and_replayed_tasks_are_never_promoted(self):
        good = self.task(1, '@s/lib#build')
        self.task(2, '@s/a#build', code=1)
        self.task(3, '@s/b#build', code=None)  # cancelled: no exit code
        self.task(4, '@s/c#build', code=...)  # no execution record at all
        self.task(5, '@s/d#build', code=130)
        self.task(6, '@s/e#build', code=True)  # a bool is not an exit code
        self.task(7, '@s/f#build', code='0')
        self.task(8, '@s/g#build', status='HIT')  # replayed: nothing ran
        self.task(9, '@s/h#build', status='CANCELLED')
        self.task(10, '@s/i#build', status=None)
        self.summarize()
        records, _ = self.records()
        self.assertEqual(records, [('meta', good), ('archive', good), ('end', None)])

    def test_a_hash_that_failed_in_any_summary_or_has_two_task_ids_is_not_promoted(self):
        good = self.task(1, '@s/lib#build')
        both = self.task(2, '@s/a#build')
        clash = self.task(3, '@s/b#build')
        self.summarize()
        self.summarize([{'taskId': '@s/a#build', 'hash': both, 'cache': {'status': 'MISS'},
                         'execution': {'exitCode': 1}},
                        {'taskId': '@s/other#build', 'hash': clash, 'cache': {'status': 'MISS'},
                         'execution': {'exitCode': 0}}])
        records, _ = self.records()
        self.assertEqual(records, [('meta', good), ('archive', good), ('end', None)])

    def test_a_replay_in_a_later_summary_does_not_hide_the_run_that_executed_it(self):
        name = self.task(1, '@s/lib#build')
        self.summarize()
        self.summarize([{'taskId': '@s/lib#build', 'hash': name, 'cache': {'status': 'HIT'}}])
        self.assertEqual(self.records()[0], [('meta', name), ('archive', name), ('end', None)])

    def test_a_file_the_summaries_do_not_name_is_never_promoted(self):
        listed = self.task(1, '@s/lib#build')
        stale = hash_of(99)  # a leftover or planted entry: present on disk, in no summary
        (self.cache / f'{stale}.tar.zst').write_bytes(ZSTD + b'stale')
        (self.cache / f'{stale}-meta.json').write_text('{}')
        self.summarize()
        self.assertEqual(self.records()[0], [('meta', listed), ('archive', listed), ('end', None)])

    def test_a_summary_naming_a_bad_hash_or_task_promotes_nothing_for_it(self):
        good = self.task(1, '@s/lib#build')
        for bad_hash in ('../../etc/passwd', hash_of(5).upper(), '0' * 15, '0' * 17, '', None, 5, 'g' * 16):
            self.tasks.append({'taskId': '@s/x#build', 'hash': bad_hash, 'cache': {'status': 'MISS'},
                               'execution': {'exitCode': 0}})
        for bad_task in ('', 'a b#build', '../../x' + '#' * 200, None, 7):
            self.tasks.append({'taskId': bad_task, 'hash': hash_of(77), 'cache': {'status': 'MISS'}, 'execution': {'exitCode': 0}})
        (self.cache / f'{hash_of(77)}.tar.zst').write_bytes(ZSTD + b'x')
        (self.cache / f'{hash_of(77)}-meta.json').write_text('{}')
        self.summarize()
        self.assertEqual(self.records()[0], [('meta', good), ('archive', good), ('end', None)])

    def test_unusable_summaries_are_skipped_without_failing(self):
        good = self.task(1, '@s/lib#build')
        self.summarize()
        runs = self.repo / '.turbo' / 'runs'
        (runs / 'MALFORMED00000001.json').write_text('{not json')
        (runs / 'DUPLICATE00000001.json').write_text('{"tasks": [], "tasks": []}')
        (runs / 'NOTANOBJECT000001.json').write_text('[1]')
        os.mkfifo(runs / 'FIFOFIFO00000001.json')
        (runs / 'bad name.json').write_text('{}')
        (runs / 'OUTSIDE000000001.json').symlink_to(self.temp / 'elsewhere')
        self.assertEqual(self.records()[0], [('meta', good), ('archive', good), ('end', None)])

    def test_no_summaries_at_all_means_nothing_to_promote(self):
        self.task(1, '@s/lib#build')
        records, summary = self.records()
        self.assertEqual(records, [('end', None)])
        self.assertEqual(summary['candidates'], 0)

    def test_a_symlinked_runs_directory_or_cache_directory_is_refused(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        real = self.temp / 'real-cache'
        self.cache.rename(real)
        self.cache.symlink_to(real, target_is_directory=True)
        with self.assertRaises(self.promote.PromoteError):
            self.read()
        self.cache.unlink()
        real.rename(self.cache)
        runs = self.repo / '.turbo' / 'runs'
        runs.rename(self.temp / 'real-runs')
        runs.symlink_to(self.temp / 'real-runs', target_is_directory=True)
        self.assertEqual(self.records()[0], [('end', None)])  # not followed: nothing is read through it


class ReaderRefuses(Job):
    def only_end(self, **extra):
        records, summary = self.records(**extra)
        self.assertEqual(records, [('end', None)], summary)
        return summary

    def test_a_symlink_a_fifo_a_directory_or_a_missing_file_in_place_of_an_entry_file(self):
        outside = self.temp / 'outside'
        outside.write_bytes(ZSTD + b'secret')
        kinds = {}
        for number, kind in enumerate(('archive-symlink', 'meta-symlink', 'archive-fifo', 'meta-fifo', 'archive-dir',
                                       'archive-missing', 'meta-missing'), 1):
            kinds[kind] = self.task(number, f'@s/p{number}#build')
        self.summarize()
        for kind, name in kinds.items():
            which = ('.tar.zst' if kind.startswith('archive') else '-meta.json')
            path = self.cache / (name + which)
            if kind.endswith('missing'):
                path.unlink()
                continue
            path.unlink()
            if kind.endswith('symlink'):
                path.symlink_to(outside)
            elif kind.endswith('fifo'):
                os.mkfifo(path)
            else:
                path.mkdir()
        summary = self.only_end()
        self.assertEqual(summary['emitted'], 0)

    def test_oversize_and_not_zstd_files_are_refused(self):
        self.task(1, '@s/big#build')
        self.task(2, '@s/plain#build')
        self.task(3, '@s/meta#build')
        self.summarize()
        (self.cache / f'{hash_of(2)}.tar.zst').write_bytes(b'not zstd at all')
        (self.cache / f'{hash_of(3)}-meta.json').write_text('x' * 5000)
        with patch.object(self.promote, 'MAX_ARCHIVE', 10):
            self.only_end()

    def test_a_test_task_without_a_green_report_is_not_promoted_and_nor_is_its_report(self):
        for number, report in enumerate((None, {'success': False, 'numFailedTests': 1}, 'garbage', [1]), 1):
            self.task(number, f'@s/p{number}#test', report=None)
            if report is not None:
                (self.vitest / f'@s+p{number}#test.json').write_text(report if isinstance(report, str) else json.dumps(report))
        pending = green_report()
        pending['testResults'][0]['assertionResults'][0]['status'] = 'pending'  # a test that never finished
        self.task(5, '@s/p5#test', report=pending)
        failed_suite = green_report()
        failed_suite['numFailedTestSuites'] = 1
        self.task(6, '@s/p6#test', report=failed_suite)
        self.summarize()
        self.only_end()

    def test_a_report_that_is_a_symlink_a_fifo_or_too_big_is_refused(self):
        outside = self.temp / 'outside.json'
        outside.write_text(json.dumps(green_report()))
        self.task(1, '@s/link#test', report=None)
        (self.vitest / '@s+link#test.json').symlink_to(outside)
        self.task(2, '@s/fifo#test', report=None)
        os.mkfifo(self.vitest / '@s+fifo#test.json')
        self.task(3, '@s/big#test')
        self.summarize()
        with patch.object(self.promote, 'MAX_REPORT', 50):
            self.only_end()

    def test_the_vitest_directory_must_come_from_the_history_inside_the_runs_root(self):
        self.task(1, '@s/web#test')
        self.summarize()
        for log_dir in ('/etc', self.runs_root + '/../../etc', '', None, 5, self.runs_root):
            with self.subTest(log_dir=log_dir):
                self.history(log_dir)
                self.only_end()
        (self.repo / '.preflight-history.jsonl').unlink()
        self.only_end()
        os.mkfifo(self.repo / '.preflight-history.jsonl')
        self.only_end()

    def test_a_task_id_cannot_climb_out_of_the_report_directory(self):
        outside = self.temp / 'preflight-runs' / 'secret.json'
        outside.write_text(json.dumps(green_report()))
        for number, task_id in enumerate(('a/../../x#test', '../secret#test', '/etc/passwd#test', '..#test'), 1):
            self.task(number, task_id, report=None)
        self.summarize()
        self.only_end()

    def test_a_stream_that_would_pass_the_byte_budget_skips_the_extra_entries(self):
        self.task(1, '@s/a#build')
        self.task(2, '@s/b#build')
        self.summarize()
        with patch.object(self.promote, 'MAX_STREAM', 100):
            records, summary = self.records()
        self.assertEqual(records, [('meta', hash_of(1)), ('archive', hash_of(1)), ('end', None)])
        self.assertEqual(summary['skipped'], {'stream budget': 1})

    def test_at_most_max_entries_are_listed(self):
        for number in range(1, 8):
            self.task(number, f'@s/p{number}#build')
        self.summarize()
        with patch.object(self.promote, 'MAX_ENTRIES', 3):
            records, _ = self.records()
        self.assertEqual(len([r for r in records if r[0] == 'archive']), 3)

    def test_a_file_that_changes_while_it_is_read_breaks_the_stream_instead_of_continuing_it(self):
        name = self.task(1, '@s/a#build')
        self.task(2, '@s/b#build')
        self.summarize()
        archive = self.cache / f'{name}.tar.zst'
        real = self.promote.open_regular

        def shrink_after_open(directory, file, limit):
            opened = real(directory, file, limit)
            if file == name + '.tar.zst':
                os.truncate(archive, 6)
            return opened

        with patch.object(self.promote, 'open_regular', shrink_after_open), self.assertRaises(self.promote.StreamBroken):
            self.read()


class Pipeline(Job):
    """The reader's stream into the writer, as the worker connects them."""

    def setUp(self):
        super().setUp()
        self.store = self.temp / 'store'
        self.store.mkdir(mode=0o700)
        self.wspec = {'store': str(self.store), 'profile': PROFILE, 'origin': ORIGIN}

    def install(self, **extra):
        data, _ = self.read()
        return self.promote.writer({**self.wspec, **extra}, io.BytesIO(data))

    def stored(self):
        return sorted(str(p.relative_to(self.store)) for p in self.store.rglob('*') if p.is_file())


class WriterInstalls(Pipeline):
    def test_it_installs_entries_with_provenance_and_private_modes(self):
        build = self.task(1, '@s/lib#build')
        test = self.task(2, '@s/web#test')
        self.summarize()
        result = self.install()
        self.assertEqual(sorted(result['installed']), sorted([build, test]))
        self.assertEqual(self.stored(), sorted([
            f'turbo/{PROFILE}/{build}.tar.zst', f'turbo/{PROFILE}/{build}-meta.json',
            f'turbo/{PROFILE}/{test}.tar.zst', f'turbo/{PROFILE}/{test}-meta.json', f'evidence/{PROFILE}/{test}.json',
            f'evidence/{PROFILE}/{build}.json']))  # every entry has evidence: a report for a test, a note for the rest
        for path in self.store.rglob('*'):
            self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600' if path.is_file() else '0o700', str(path))
        evidence = json.loads((self.store / 'evidence' / PROFILE / f'{test}.json').read_text())
        self.assertEqual(evidence, {'schema': 1, 'task': '@s/web#test', 'hash': test, 'report': green_report(), 'origin': ORIGIN})
        self.assertEqual((self.store / 'turbo' / PROFILE / f'{build}.tar.zst').read_bytes(), ZSTD + b'archive of @s/lib#build')
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])

    def test_what_it_installs_is_what_the_server_serves(self):
        name = self.task(1, '@s/lib#build')
        self.summarize()
        self.install()
        server = load_module('cache_server_for_promote', SERVER)
        fd, size, duration = server.lookup(str(self.store), PROFILE, name)
        self.assertEqual((os.read(fd, 100), duration), (ZSTD + b'archive of @s/lib#build', 5))
        self.assertEqual(size, len(ZSTD + b'archive of @s/lib#build'))
        os.close(fd)

    def test_an_entry_already_there_is_kept_with_its_first_provenance(self):
        name = self.task(1, '@s/web#test')
        self.summarize()
        self.install()
        before = {p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()}
        (self.cache / f'{name}.tar.zst').write_bytes(ZSTD + b'DIFFERENT')
        result = self.promote.writer({**self.wspec, 'origin': {**ORIGIN, 'job_id': 'b' * 32}}, io.BytesIO(self.read()[0]))
        self.assertEqual((result['installed'], result['skipped']), ([], {'present': 1}))
        self.assertEqual({p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()}, before)

    def test_an_archive_is_renamed_last_so_a_failed_install_never_exposes_one_without_its_meta_and_evidence(self):
        name = self.task(1, '@s/web#test')
        self.summarize()
        real = os.rename

        def fail_on_archive(src, dst, **kwargs):
            if dst.endswith('.tar.zst'):
                raise OSError('disk full')
            return real(src, dst, **kwargs)

        with patch.object(self.promote.os, 'rename', fail_on_archive), self.assertRaises(OSError):
            self.install()
        self.assertFalse((self.store / 'turbo' / PROFILE / f'{name}.tar.zst').exists())
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])  # temporary files are cleaned up
        # and the same when the meta (installed before the archive) is the rename that fails
        def fail_on_meta(src, dst, **kwargs):
            if dst.endswith('-meta.json'):
                raise OSError('disk full')
            return real(src, dst, **kwargs)

        with patch.object(self.promote.os, 'rename', fail_on_meta), self.assertRaises(OSError):
            self.install()
        self.assertFalse((self.store / 'turbo' / PROFILE / f'{name}.tar.zst').exists())  # no archive without its meta
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])
        server = load_module('cache_server_for_promote', SERVER)
        self.assertIsNone(server.lookup(str(self.store), PROFILE, name))  # nothing is served
        self.assertEqual(self.install()['installed'], [name])  # and a later promote still installs it

    def test_the_cap_stops_further_installs(self):
        self.task(1, '@s/a#build')
        self.task(2, '@s/b#build')
        self.summarize()
        result = self.install(max_bytes=400)  # an entry costs its archive, meta and evidence: about 300 bytes here
        self.assertEqual(len(result['installed']), 1)
        self.assertEqual(result['skipped'], {'over the cap': 1})
        self.assertEqual(self.install(max_bytes=0)['installed'], [])
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])

    def test_the_whole_thing_through_real_processes_and_a_pipe(self):
        name = self.task(1, '@s/web#test')
        self.summarize()
        code = PROMOTE.read_text()
        reader = subprocess.Popen([sys.executable, '-B', '-c', code, 'reader', json.dumps(self.spec())],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        writer = subprocess.Popen([sys.executable, '-B', '-c', code, 'writer', json.dumps(self.wspec)],
                                  stdin=reader.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        reader.stdout.close()
        out, err = writer.communicate(timeout=60)
        self.assertEqual((writer.wait(), reader.wait()), (0, 0), err)
        self.assertEqual(json.loads(out)['installed'], [name])
        self.assertEqual(json.loads(reader.stderr.read())['emitted'], 1)
        reader.stderr.close()


def frame(kind, name, body=b'', **extra):
    return json.dumps({'kind': kind, 'hash': name, 'size': len(body), **extra}, sort_keys=True).encode() + b'\n' + body


def stream(*parts, end=True):
    return b'DCI-PROMOTE 1\n' + b''.join(parts) + (b'{"kind": "end"}\n' if end else b'')


class WriterRefuses(Pipeline):
    def setUp(self):
        super().setUp()
        self.name = hash_of(1)
        self.meta = json.dumps({'hash': self.name, 'duration': 3}).encode()
        self.archive = ZSTD + b'body'
        self.report = json.dumps(green_report()).encode()

    def entry(self, test=False, **overrides):
        parts = []
        if test:
            parts.append(frame('report', self.name, self.report, task='@s/a#test'))
        parts.append(frame('meta', self.name, self.meta))
        parts.append(frame('archive', self.name, self.archive, task='@s/a#test' if test else '@s/a#build', test=test))
        return parts

    def refused(self, data, message=None):
        with self.assertRaises(self.promote.PromoteError) as caught:
            self.promote.writer(self.wspec, io.BytesIO(data))
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])  # nothing half-written is left
        if message:
            self.assertIn(message, str(caught.exception))
        return caught.exception

    def test_a_good_stream_installs(self):
        result = self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        self.assertEqual(result['installed'], [self.name])
        result = self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry(test=True))))  # present: kept
        self.assertEqual(result['skipped'], {'present': 1})

    def test_bad_hashes_paths_and_names_are_refused_and_nothing_is_written_outside_the_store(self):
        def outside():
            return sorted(str(p) for p in self.temp.rglob('*') if self.store not in p.parents and p != self.store)

        before = outside()
        for bad in ('../../x', '../' * 8 + 'etc/passwd', self.name.upper(), self.name[:-1], self.name + '0', 'g' * 16,
                    self.name + '.tar.zst', '', '/abs/path', 'a/b', self.name + '/../x', self.name + '\x00', None, 7):
            with self.subTest(hash=bad):
                header = json.dumps({'kind': 'meta', 'hash': bad, 'size': len(self.meta)}).encode() + b'\n' + self.meta
                self.refused(stream(header))
        self.assertEqual(outside(), before)

    def test_bad_kinds_sizes_and_extra_keys_are_refused(self):
        for header in ({'kind': 'delete', 'hash': self.name, 'size': 1}, {'kind': 'meta', 'hash': self.name, 'size': -1},
                       {'kind': 'meta', 'hash': self.name, 'size': 'x'}, {'kind': 'meta', 'hash': self.name, 'size': True},
                       {'kind': 'meta', 'hash': self.name, 'size': 10**9}, {'kind': 'meta', 'hash': self.name},
                       {'kind': 'meta', 'hash': self.name, 'size': 1, 'path': '/etc/x'},
                       {'kind': 'meta', 'hash': self.name, 'size': 1, 'task': '@s/a#build'},
                       {'kind': 'archive', 'hash': self.name, 'size': 1, 'task': '@s/a#build'},
                       {'kind': 'archive', 'hash': self.name, 'size': 1, 'task': 'a b', 'test': False},
                       {'kind': 'archive', 'hash': self.name, 'size': 1, 'task': '@s/a#build', 'test': 1},
                       [1, 2], 'x', 7, None):
            with self.subTest(header=header):
                self.refused(stream(json.dumps(header).encode() + b'\nx' * 4))

    def test_an_archive_must_be_zstd_and_bounded(self):
        self.archive = b'PK\x03\x04 not zstd'
        self.refused(stream(*self.entry()), 'zstd')
        self.archive = ZSTD[:3]
        self.refused(stream(*self.entry()), 'zstd')
        self.archive = ZSTD + b'x' * 100
        with patch.object(self.promote, 'MAX_ARCHIVE', 50):
            self.refused(stream(*self.entry()), 'size')

    def test_meta_must_be_a_json_object_for_that_hash(self):
        for meta in (b'not json', b'[1]', json.dumps({'hash': hash_of(2)}).encode(), b''):
            with self.subTest(meta=meta):
                self.meta = meta
                self.refused(stream(*self.entry()), 'meta')

    def test_an_archive_needs_its_meta_first_and_a_test_archive_its_green_report(self):
        self.refused(stream(frame('archive', self.name, self.archive, task='@s/a#build', test=False)), 'before its meta')
        self.refused(stream(frame('meta', self.name, self.meta),
                            frame('archive', self.name, self.archive, task='@s/a#test', test=True)), 'without its report')
        self.report = json.dumps({**green_report(), 'success': False}).encode()
        self.refused(stream(*self.entry(test=True)), 'not green')
        self.report = json.dumps(green_report()).encode()
        self.refused(stream(frame('report', self.name, self.report, task='@s/a#build'), frame('meta', self.name, self.meta),
                            frame('archive', self.name, self.archive, task='@s/a#build', test=False)), 'not a test')
        self.refused(stream(frame('meta', self.name, self.meta), frame('report', self.name, self.report, task='@s/a#test'),
                            frame('archive', self.name, self.archive, task='@s/a#test', test=True)), 'out of order')

    def test_a_truncated_or_unterminated_or_overlong_stream_is_refused_and_leaves_no_temp_file(self):
        full = stream(*self.entry())
        for cut in (len(full) - 5, len(full) - 20, len(full) // 2, 20, 5):
            with self.subTest(cut=cut):
                self.refused(full[:cut])
        self.refused(stream(*self.entry(), end=False))  # no end record
        self.refused(stream(*self.entry()) + b'trailing')
        self.refused(stream(*self.entry()) + b'{"kind": "end"}\n')
        self.refused(b'')
        self.refused(b'DCI-PROMOTE 2\n')
        self.refused(b'GET / HTTP/1.1\r\n\r\n')
        self.refused(stream(frame('meta', self.name, self.meta), end=True), 'no archive')  # an entry without an archive
        self.refused(b'DCI-PROMOTE 1\n' + b'x' * 5000 + b'\n')  # an oversize header

    def test_entries_before_a_bad_record_stay_installed_and_complete(self):
        other = hash_of(2)
        data = stream(*self.entry(), frame('meta', other, self.meta), frame('archive', other, ZSTD + b'x', task='@s/b#build', test=False)[:-3])
        with self.assertRaises(self.promote.PromoteError):
            self.promote.writer(self.wspec, io.BytesIO(data))
        self.assertTrue((self.store / 'turbo' / PROFILE / f'{self.name}.tar.zst').is_file())
        self.assertFalse((self.store / 'turbo' / PROFILE / f'{other}.tar.zst').exists())
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])

    def test_too_many_records_are_refused(self):
        def complete(n):
            return [frame('meta', hash_of(n), json.dumps({'hash': hash_of(n)}).encode()),
                    frame('archive', hash_of(n), ZSTD + b'x', task='@s/a#build', test=False)]
        with patch.object(self.promote, 'MAX_ENTRIES', 2):
            self.refused(stream(*[part for n in range(1, 5) for part in complete(n)]), 'too many entries')
            self.assertEqual(sorted(p.name for p in self.store.rglob('*.tar.zst')), [hash_of(1) + '.tar.zst', hash_of(2) + '.tar.zst'])

    def test_a_symlink_in_the_store_is_never_followed(self):
        outside = self.temp / 'outside'
        outside.mkdir()
        for parts in (('turbo',), ('turbo', PROFILE), ('evidence',)):
            with self.subTest(parts=parts):
                subprocess.run(['rm', '-rf', str(self.store)], check=True)
                self.store.mkdir(mode=0o700)
                path = self.store.joinpath(*parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(outside, target_is_directory=True)
                with self.assertRaises(self.promote.PromoteError):
                    self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry(test=True))))
                self.assertEqual(list(outside.iterdir()), [])

    def test_a_symlink_at_an_entry_name_is_never_followed_and_a_complete_entry_is_kept(self):
        outside = self.temp / 'outside'
        outside.write_text('precious')
        directory = self.store / 'turbo' / PROFILE
        directory.mkdir(parents=True, mode=0o700)
        (directory / f'{self.name}.tar.zst').symlink_to(outside)
        # with no evidence the entry is not complete: the writer replaces the LINK (never its target) with the entry
        result = self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        self.assertEqual((result['installed'], result['skipped']), ([self.name], {}))
        self.assertEqual(outside.read_text(), 'precious')
        self.assertFalse((directory / f'{self.name}.tar.zst').is_symlink())
        # a symlinked archive WITH its evidence is a complete entry that is kept, and its target is untouched
        (directory / f'{self.name}.tar.zst').unlink()
        (directory / f'{self.name}.tar.zst').symlink_to(outside)
        result = self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        self.assertEqual(result['skipped'], {'present': 1})
        self.assertEqual(outside.read_text(), 'precious')

    def test_a_store_that_is_not_private_to_the_cache_account_is_refused(self):
        self.store.chmod(0o755)
        with self.assertRaises(self.promote.PromoteError):
            self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        self.store.chmod(0o700)
        with patch.object(self.promote.os, 'geteuid', return_value=os.geteuid() + 1), self.assertRaises(self.promote.PromoteError):
            self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        self.assertEqual(self.stored(), [])

    def test_bad_provenance_and_profile_are_refused(self):
        for origin in ({}, {**ORIGIN, 'job_id': 'x'}, {**ORIGIN, 'commit': 'c' * 39}, {**ORIGIN, 'finished_at': 'yesterday'},
                       {**ORIGIN, 'extra': 'x'}, {**ORIGIN, 'tree': None}, None):
            with self.subTest(origin=origin), self.assertRaises(self.promote.PromoteError):
                self.promote.writer({**self.wspec, 'origin': origin}, io.BytesIO(stream(*self.entry())))
        for profile in ('../x', 'A' * 16, '', 'short'):
            with self.subTest(profile=profile), self.assertRaises(self.promote.PromoteError):
                self.promote.writer({**self.wspec, 'profile': profile}, io.BytesIO(stream(*self.entry())))


class Store(Timeout):
    """A store of entries with chosen sizes and last-hit times, for eviction, the cap and wipe."""

    def setUp(self):
        super().setUp()
        self.store = self.temp / 'store'
        (self.store / 'turbo' / PROFILE).mkdir(parents=True, mode=0o700)
        (self.store / 'evidence' / PROFILE).mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        self.now = 1_800_000_000.0

    def entry(self, number, size=100, days_ago=1, evidence=False, profile=PROFILE):
        name = hash_of(number)
        turbo = self.store / 'turbo' / profile
        turbo.mkdir(exist_ok=True, mode=0o700)
        (turbo / f'{name}.tar.zst').write_bytes(b'x' * size)
        (turbo / f'{name}-meta.json').write_bytes(b'{}')
        stamp = self.now - days_ago * 86400
        os.utime(turbo / f'{name}.tar.zst', (stamp, stamp))
        if evidence:
            (self.store / 'evidence' / profile).mkdir(exist_ok=True, mode=0o700)
            (self.store / 'evidence' / profile / f'{name}.json').write_bytes(b'e' * 10)
        return name

    def left(self):
        return sorted(p.name for p in (self.store / 'turbo' / PROFILE).glob('*.tar.zst'))

    def evict(self, **spec):
        return self.promote.evict({'store': str(self.store), **spec}, now=self.now)


class Eviction(Store):
    def test_entries_not_hit_for_fourteen_days_go_first_with_their_meta_and_evidence(self):
        old = self.entry(1, days_ago=15, evidence=True)
        fresh = self.entry(2, days_ago=13, evidence=True)
        result = self.evict()
        self.assertEqual(self.left(), [fresh + '.tar.zst'])
        self.assertFalse((self.store / 'turbo' / PROFILE / f'{old}-meta.json').exists())
        self.assertFalse((self.store / 'evidence' / PROFILE / f'{old}.json').exists())
        self.assertTrue((self.store / 'evidence' / PROFILE / f'{fresh}.json').exists())
        self.assertEqual((result['entries'], result['remaining']), (1, 1))

    def test_the_age_and_the_cap_are_the_specs(self):
        self.entry(1, days_ago=3)
        self.entry(2, days_ago=1)
        self.evict(max_age_days=2)
        self.assertEqual(self.left(), [hash_of(2) + '.tar.zst'])

    def test_over_the_cap_the_oldest_last_hit_goes_first_until_it_fits(self):
        for number, days in ((1, 5), (2, 1), (3, 9), (4, 3)):
            self.entry(number, size=1000, days_ago=days)
        # each entry costs 1002 bytes (archive + meta); keep room for two
        result = self.evict(max_bytes=2100)
        self.assertEqual(self.left(), [hash_of(2) + '.tar.zst', hash_of(4) + '.tar.zst'])
        self.assertEqual(result['entries'], 2)

    def test_an_entry_that_is_served_stays_because_serving_moves_its_last_hit(self):
        server = load_module('cache_server_for_evict', SERVER)
        for number, days in ((1, 9), (2, 1)):
            self.entry(number, size=1000, days_ago=days, evidence=True)  # a served entry has its evidence
        archive = self.store / 'turbo' / PROFILE / f'{hash_of(1)}.tar.zst'
        stamp = time.time() - 9 * 86400  # real time, because the server stamps with the real clock
        os.utime(archive, (stamp, stamp))
        fd, *_ = server.lookup(str(self.store), PROFILE, hash_of(1))
        os.utime(fd, None)
        os.close(fd)
        self.now = time.time()
        os.utime(self.store / 'turbo' / PROFILE / f'{hash_of(2)}.tar.zst', (self.now - 86400, self.now - 86400))
        self.evict(max_bytes=1100)
        self.assertEqual(self.left(), [hash_of(1) + '.tar.zst'])  # 1 was hit just now; 2 is a day old: the older hit goes

    def test_nothing_is_removed_when_the_store_fits(self):
        for number in range(3):
            self.entry(number)
        self.assertEqual(self.evict()['entries'], 0)
        self.assertEqual(len(self.left()), 3)

    def test_stale_temporary_files_and_orphans_are_removed_and_fresh_temporaries_kept(self):
        keep = self.entry(1)
        turbo = self.store / 'turbo' / PROFILE
        stale, fresh = turbo / '.tmp-aaaa', turbo / '.tmp-bbbb'
        stale.write_bytes(b'x')
        fresh.write_bytes(b'x')
        os.utime(stale, (self.now - 7200, self.now - 7200))
        os.utime(fresh, (self.now - 60, self.now - 60))
        (turbo / f'{hash_of(8)}-meta.json').write_bytes(b'{}')  # a meta whose archive never arrived
        (self.store / 'evidence' / PROFILE / f'{hash_of(9)}.json').write_bytes(b'{}')  # evidence of nothing
        result = self.evict()
        self.assertFalse(stale.exists() or (turbo / f'{hash_of(8)}-meta.json').exists())
        self.assertFalse((self.store / 'evidence' / PROFILE / f'{hash_of(9)}.json').exists())
        self.assertTrue(fresh.exists() and (turbo / f'{keep}.tar.zst').exists())
        self.assertEqual(result['temp_or_orphan'], 3)

    def test_other_profiles_age_out_and_empty_ones_are_dropped_except_the_current_one(self):
        other = 'ffffffffffffffff'
        self.entry(1, days_ago=20, profile=other)
        self.entry(2, days_ago=20)
        self.evict(keep_profile=PROFILE)
        self.assertFalse((self.store / 'turbo' / other).exists())
        self.assertTrue((self.store / 'turbo' / PROFILE).is_dir())

    def test_symlinks_in_the_store_are_neither_followed_nor_counted(self):
        outside = self.temp / 'outside'
        outside.mkdir()
        (outside / 'precious').write_bytes(b'p' * 5000)
        turbo = self.store / 'turbo' / PROFILE
        (turbo / f'{hash_of(5)}.tar.zst').symlink_to(outside / 'precious')
        (self.store / 'turbo' / 'eeeeeeeeeeeeeeee').symlink_to(outside, target_is_directory=True)
        os.mkfifo(turbo / f'{hash_of(6)}.tar.zst')
        self.evict(max_bytes=0)
        self.assertEqual(list(outside.iterdir()), [outside / 'precious'])
        self.assertEqual((outside / 'precious').stat().st_size, 5000)

    def test_a_store_not_private_to_the_account_is_refused(self):
        self.store.chmod(0o770)
        with self.assertRaises(self.promote.PromoteError):
            self.evict()

    def test_an_empty_store_and_a_missing_profile_are_fine(self):
        subprocess.run(['rm', '-rf', str(self.store / 'turbo' / PROFILE), str(self.store / 'evidence' / PROFILE)], check=True)
        self.assertEqual(self.evict()['entries'], 0)


class Wipe(Store):
    def test_it_empties_both_trees_and_keeps_the_directories(self):
        self.entry(1, evidence=True)
        (self.store / 'turbo' / PROFILE / 'deep' / 'er').mkdir(parents=True)
        (self.store / 'turbo' / PROFILE / 'deep' / 'er' / 'x').write_bytes(b'x')
        (self.store / 'stray').write_bytes(b'kept')
        result = self.promote.wipe({'store': str(self.store)})
        self.assertGreaterEqual(result['removed'], 4)
        self.assertEqual(sorted(p.name for p in (self.store / 'turbo').iterdir()), [])
        self.assertEqual(sorted(p.name for p in (self.store / 'evidence').iterdir()), [])
        self.assertTrue((self.store / 'stray').exists())
        self.assertEqual(self.promote.wipe({'store': str(self.store)})['removed'], 0)  # idempotent

    def test_it_never_follows_a_link(self):
        outside = self.temp / 'outside'
        outside.mkdir()
        (outside / 'precious').write_bytes(b'p')
        (self.store / 'turbo' / PROFILE / 'link').symlink_to(outside, target_is_directory=True)
        (self.store / 'turbo' / PROFILE / 'file-link').symlink_to(outside / 'precious')
        self.promote.wipe({'store': str(self.store)})
        self.assertEqual((outside / 'precious').read_bytes(), b'p')
        self.assertEqual(list((self.store / 'turbo').iterdir()), [])
        # a symlinked tree root is refused, not emptied through
        subprocess.run(['rm', '-rf', str(self.store / 'evidence')], check=True)
        (self.store / 'evidence').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(self.promote.PromoteError):
            self.promote.wipe({'store': str(self.store)})
        self.assertEqual((outside / 'precious').read_bytes(), b'p')

    def test_a_store_not_private_to_the_account_is_refused_and_a_depth_bomb_is_refused(self):
        self.store.chmod(0o755)
        with self.assertRaises(self.promote.PromoteError):
            self.promote.wipe({'store': str(self.store)})
        self.store.chmod(0o700)
        path = self.store / 'turbo'
        for _ in range(12):
            path = path / 'd'
        path.mkdir(parents=True)
        with self.assertRaises(self.promote.PromoteError):
            self.promote.wipe({'store': str(self.store)})

    def test_through_the_command_line_as_the_worker_runs_it(self):
        self.entry(1)
        done = subprocess.run([sys.executable, '-B', '-c', PROMOTE.read_text(), 'wipe', json.dumps({'store': str(self.store)})],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {'removed': 2}))
        for argv in (['nonsense', '{}'], ['wipe', '{"store": "relative"}'], ['wipe', '{}'], ['reader', 'not json']):
            bad = subprocess.run([sys.executable, '-B', '-c', PROMOTE.read_text(), *argv], capture_output=True, text=True, timeout=60)
            self.assertEqual(bad.returncode, 1, argv)
            self.assertNotIn('Traceback', bad.stderr)


if __name__ == '__main__':
    unittest.main()
