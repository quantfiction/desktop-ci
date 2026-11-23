"""Receipt v4, step 4: the cache programs.

An entry proves itself or is a miss: the writer stores evidence for every entry (a report for a test task, a note for
the rest), the read-only server serves an archive only when its evidence is there, and a new `restore` mode hands
the cache hits' stored reports back to the worker, re-validated, so a job that served its tests from the cache can
still show them. `replace` lets a forced job refresh entries the store already holds."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.helpers import ROOT, load_module
from tests.test_cache_promote import (COMMIT, JOB, ORIGIN, PROFILE, PROMOTE, SERVER, TREE, ZSTD, Pipeline, Timeout, frame,
                                      green_report, hash_of, stream)

BUILD, TEST = '@s/lib#build', '@s/web#test'


class EvidenceForEveryEntry(Pipeline):
    def evidence(self, name):
        return json.loads((self.store / 'evidence' / PROFILE / f'{name}.json').read_text())

    def test_a_task_that_is_not_a_test_gets_a_note_instead_of_a_report(self):
        build = self.task(1, BUILD)
        self.summarize()
        self.install()
        self.assertEqual(self.evidence(build), {'schema': 2, 'kind': 'other', 'task': BUILD, 'hash': build, 'origin': ORIGIN})
        path = self.store / 'evidence' / PROFILE / f'{build}.json'
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')

    def test_a_test_task_keeps_the_schema_1_evidence_with_its_report(self):
        test = self.task(1, TEST)
        self.summarize()
        self.install()
        self.assertEqual(self.evidence(test), {'schema': 1, 'task': TEST, 'hash': test, 'report': green_report(), 'origin': ORIGIN})

    def test_the_store_accounts_for_the_evidence_it_adds(self):
        self.task(1, BUILD)
        self.summarize()
        used = lambda: self.promote.tree_size(os.open(self.store, os.O_RDONLY))[0]
        self.install()
        sizes = {p.name: p.stat().st_size for p in self.store.rglob('*') if p.is_file()}
        self.assertEqual(used(), sum(sizes.values()))
        self.assertEqual(len(sizes), 3)  # archive, meta, evidence
        # a cap that fits the archive and meta but not the note now refuses the entry
        self.setUp()
        self.task(1, BUILD)
        self.summarize()
        small = sum(v for k, v in sizes.items() if not k.endswith('.json') or k.endswith('-meta.json')) + 1
        self.assertEqual(self.install(max_bytes=small)['skipped'], {'over the cap': 1})

    def test_an_entry_with_an_archive_but_no_evidence_is_not_present_and_is_completed(self):
        build = self.task(1, BUILD)
        self.summarize()
        self.install()
        (self.store / 'evidence' / PROFILE / f'{build}.json').unlink()  # an entry from before evidence existed
        result = self.install(origin={**ORIGIN, 'job_id': 'b' * 32})
        self.assertEqual((result['installed'], result['skipped']), ([build], {}))
        self.assertEqual(self.evidence(build)['origin']['job_id'], 'b' * 32)

    def test_evidence_that_is_not_a_regular_file_does_not_count_as_present(self):
        build = self.task(1, BUILD)
        self.summarize()
        self.install()
        path = self.store / 'evidence' / PROFILE / f'{build}.json'
        path.unlink()
        outside = self.temp / 'outside'
        outside.write_text('precious')
        path.symlink_to(outside)
        result = self.install()
        self.assertEqual(result['installed'], [build])
        self.assertEqual(outside.read_text(), 'precious')  # the link was replaced, never followed
        self.assertFalse(path.is_symlink())

    def test_an_entry_that_is_complete_is_kept_with_its_first_provenance(self):
        build = self.task(1, BUILD)
        self.summarize()
        self.install()
        result = self.install(origin={**ORIGIN, 'job_id': 'b' * 32})
        self.assertEqual((result['installed'], result['skipped']), ([], {'present': 1}))
        self.assertEqual(self.evidence(build)['origin']['job_id'], JOB)


class Replace(Pipeline):
    def test_replace_overwrites_a_complete_entry_with_this_jobs(self):
        test = self.task(1, TEST)
        self.summarize()
        self.install()
        (self.cache / f'{test}.tar.zst').write_bytes(ZSTD + b'NEWER')
        (self.vitest / (TEST.replace('/', '+') + '.json')).write_text(json.dumps(green_report(7)))
        later = {**ORIGIN, 'job_id': 'b' * 32}
        result = self.install(origin=later, replace=True)
        self.assertEqual((result['installed'], result['skipped']), ([test], {}))
        self.assertEqual((self.store / 'turbo' / PROFILE / f'{test}.tar.zst').read_bytes(), ZSTD + b'NEWER')
        evidence = json.loads((self.store / 'evidence' / PROFILE / f'{test}.json').read_text())
        self.assertEqual((evidence['origin'], evidence['report']['numPassedTests']), (later, 7))
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])

    def test_without_replace_nothing_is_overwritten(self):
        test = self.task(1, TEST)
        self.summarize()
        self.install()
        (self.cache / f'{test}.tar.zst').write_bytes(ZSTD + b'NEWER')
        self.assertEqual(self.install(replace=False)['skipped'], {'present': 1})
        self.assertEqual((self.store / 'turbo' / PROFILE / f'{test}.tar.zst').read_bytes(), ZSTD + b'archive of ' + TEST.encode())

    def test_replace_must_be_a_real_boolean(self):
        self.task(1, BUILD)
        self.summarize()
        for bad in ('true', 1, None, [], 'yes'):
            with self.subTest(replace=bad), self.assertRaises(self.promote.PromoteError):
                self.install(replace=bad)

    def test_a_replaced_entry_is_never_visible_without_its_meta_and_evidence(self):
        test = self.task(1, TEST)
        self.summarize()
        self.install()
        real = os.rename

        def fail_on_archive(src, dst, **kwargs):
            if dst.endswith('.tar.zst'):
                raise OSError('disk full')
            return real(src, dst, **kwargs)

        with patch.object(self.promote.os, 'rename', fail_on_archive), self.assertRaises(OSError):
            self.install(replace=True, origin={**ORIGIN, 'job_id': 'b' * 32})
        # the older generation was purged first, so a job that dies half way leaves no stale archive to be served
        self.assertFalse((self.store / 'turbo' / PROFILE / f'{test}.tar.zst').exists())
        self.assertEqual([p for p in self.store.rglob('.tmp-*')], [])


class ReplacePurgesTheOlderGeneration(Pipeline):
    """A forced job re-executed everything, so what it promotes is the whole store: an entry it did not emit was made
    at some other commit, possibly with a forced-path input that differs from this one, and must not survive."""

    def two_generations(self):
        old_build = self.task(1, BUILD)
        old_test = self.task(2, TEST)
        self.summarize()
        self.install()
        self.tasks.clear()
        self.summaries = 0
        for child in list(self.repo.joinpath('.turbo', 'runs').iterdir()):
            child.unlink()
        new_build = self.task(3, BUILD)  # the task's source changed: another hash for the same task
        self.summarize()
        return old_build, old_test, new_build

    def test_a_forced_promote_removes_every_entry_it_did_not_emit(self):
        old_build, old_test, new_build = self.two_generations()
        result = self.install(replace=True)
        self.assertEqual(result['installed'], [new_build])
        left = sorted(p.name for p in self.store.rglob('*') if p.is_file())
        self.assertEqual(left, sorted([f'{new_build}.tar.zst', f'{new_build}-meta.json', f'{new_build}.json']))
        self.assertEqual(self.promote.tree_size(os.open(self.store, os.O_RDONLY | os.O_DIRECTORY))[1], True)

    def test_without_replace_the_older_generation_stays(self):
        old_build, old_test, new_build = self.two_generations()
        self.install()
        names = {p.name for p in self.store.rglob('*.tar.zst')}
        self.assertEqual(names, {f'{old_build}.tar.zst', f'{old_test}.tar.zst', f'{new_build}.tar.zst'})

    def test_only_the_profile_being_promoted_is_purged(self):
        self.two_generations()
        other = self.store / 'turbo' / 'ffffffffffffffff'
        other.mkdir(parents=True, mode=0o700)
        (other / f'{hash_of(9)}.tar.zst').write_bytes(ZSTD + b'other profile')
        (self.store / 'evidence' / 'ffffffffffffffff').mkdir(parents=True, mode=0o700)
        self.install(replace=True)
        self.assertTrue((other / f'{hash_of(9)}.tar.zst').exists())

    def test_stray_temporary_files_and_a_symlink_are_removed_and_never_followed(self):
        self.two_generations()
        outside = self.temp / 'outside'
        outside.write_text('precious')
        directory = self.store / 'turbo' / PROFILE
        (directory / '.tmp-deadbeefdeadbeef').write_bytes(b'x')
        (directory / 'stray.bin').symlink_to(outside)
        self.install(replace=True)
        self.assertEqual(outside.read_text(), 'precious')
        self.assertFalse((directory / 'stray.bin').is_symlink())
        self.assertFalse((directory / '.tmp-deadbeefdeadbeef').exists())

    def test_archives_go_before_everything_else_so_nothing_half_removed_is_served(self):
        self.two_generations()
        removed = []
        real = os.unlink
        with patch.object(self.promote.os, 'unlink', lambda name, **kw: (removed.append(name), real(name, **kw))[1]):
            self.install(replace=True)
        turbo = [n for n in removed if n.endswith(('.tar.zst', '-meta.json'))]
        self.assertTrue(turbo and removed.index(next(n for n in turbo if n.endswith('-meta.json'))) > max(
            removed.index(n) for n in turbo if n.endswith('.tar.zst')))

    def test_a_symlink_to_a_directory_is_removed_as_the_link_and_the_directory_stays(self):
        self.two_generations()
        target = self.temp / 'target-dir'
        target.mkdir()
        (target / 'keep').write_text('keep')
        link = self.store / 'turbo' / PROFILE / 'link-to-a-directory'
        link.symlink_to(target)
        self.install(replace=True)
        self.assertFalse(link.is_symlink())
        self.assertEqual((target / 'keep').read_text(), 'keep')

    def test_a_stream_that_is_not_a_promote_stream_purges_nothing(self):
        old_build, old_test, _ = self.two_generations()
        with self.assertRaises(self.promote.PromoteError):
            self.promote.writer({**self.wspec, 'replace': True}, io.BytesIO(b'GET / HTTP/1.1\r\n\r\n'))
        self.assertTrue((self.store / 'turbo' / PROFILE / f'{old_build}.tar.zst').exists())

    def test_a_job_that_emits_nothing_still_replaces_the_generation_with_nothing(self):
        old_build, old_test, _ = self.two_generations()
        result = self.promote.writer({**self.wspec, 'replace': True}, io.BytesIO(stream()))
        self.assertEqual(result['installed'], [])
        self.assertEqual([p for p in self.store.rglob('*') if p.is_file()], [])

    def test_the_cap_is_measured_after_the_purge(self):
        old_build, old_test, new_build = self.two_generations()
        full = self.promote.tree_size(os.open(self.store, os.O_RDONLY | os.O_DIRECTORY))[0]
        result = self.install(replace=True, max_bytes=full)  # the old generation alone would have filled it
        self.assertEqual(result['installed'], [new_build])

    def test_a_store_that_cannot_be_measured_completely_stops_the_purge_run(self):
        self.two_generations()
        real = self.promote.tree_size
        calls = []

        def second_call_is_incomplete(root):
            calls.append(1)
            return real(root) if len(calls) == 1 else (0, False)  # the first is the writer's own start-up measure

        with patch.object(self.promote, 'tree_size', second_call_is_incomplete), self.assertRaises(self.promote.PromoteError):
            self.install(replace=True)
        self.assertEqual(len(calls), 2)


class ServerServesOnlyEntriesWithEvidence(Timeout):
    def setUp(self):
        super().setUp()
        self.server = load_module('cache_server_for_evidence', SERVER)
        self.store = self.temp / 'store'
        self.turbo = self.store / 'turbo' / PROFILE
        self.evidence = self.store / 'evidence' / PROFILE
        self.turbo.mkdir(parents=True)
        self.evidence.mkdir(parents=True)
        self.name = hash_of(1)
        (self.turbo / f'{self.name}.tar.zst').write_bytes(ZSTD + b'body')
        (self.turbo / f'{self.name}-meta.json').write_text(json.dumps({'hash': self.name, 'duration': 4}))

    def lookup(self):
        found = self.server.lookup(str(self.store), PROFILE, self.name)
        if found is not None:
            os.close(found[0])
        return found

    def test_an_archive_without_evidence_is_a_miss(self):
        self.assertIsNone(self.lookup())

    def test_an_archive_with_regular_evidence_is_served(self):
        (self.evidence / f'{self.name}.json').write_text('{}')
        found = self.lookup()
        self.assertEqual((found[1], found[2]), (len(ZSTD + b'body'), 4))

    def test_evidence_that_is_a_symlink_a_fifo_a_directory_or_too_big_is_a_miss(self):
        path = self.evidence / f'{self.name}.json'
        outside = self.temp / 'outside.json'
        outside.write_text('{}')
        path.symlink_to(outside)
        self.assertIsNone(self.lookup())
        path.unlink()
        os.mkfifo(path)
        self.assertIsNone(self.lookup())  # refused without waiting for a writer (the test's alarm would fail it)
        path.unlink()
        path.mkdir()
        self.assertIsNone(self.lookup())
        path.rmdir()
        path.write_bytes(b' ' * (self.server.MAX_EVIDENCE + 1))
        self.assertIsNone(self.lookup())

    def test_a_missing_evidence_directory_or_profile_is_a_miss(self):
        (self.evidence / f'{self.name}.json').write_text('{}')
        import shutil
        shutil.rmtree(self.store / 'evidence')
        self.assertIsNone(self.lookup())

    def test_evidence_of_another_hash_does_not_serve_this_one(self):
        (self.evidence / f'{hash_of(2)}.json').write_text('{}')
        self.assertIsNone(self.lookup())

    def test_the_server_still_never_writes_a_file_for_a_miss_or_a_hit(self):
        (self.evidence / f'{self.name}.json').write_text('{}')
        before = sorted(str(p) for p in self.store.rglob('*'))
        self.lookup()
        self.assertEqual(sorted(str(p) for p in self.store.rglob('*')), before)


class Restore(Pipeline):
    """`restore`: as the cache account, read the evidence of the cache hits a job asks for, validate it, hand it back."""

    def setUp(self):
        super().setUp()
        self.test = self.task(1, TEST)
        self.other = self.task(2, '@s/db#test:db')
        self.summarize()
        self.install()
        self.name = {TEST: self.test, '@s/db#test:db': self.other}

    def restore(self, wanted=None, **extra):
        spec = {'store': str(self.store), 'profile': PROFILE,
                'wanted': [[t, self.name[t]] for t in (self.name if wanted is None else wanted)], **extra}
        return self.promote.restore(spec)

    def evidence_path(self, task):
        return self.store / 'evidence' / PROFILE / f'{self.name[task]}.json'

    def corrupt(self, task, change):
        path = self.evidence_path(task)
        body = json.loads(path.read_text())
        change(body)
        path.write_text(json.dumps(body))

    def test_it_returns_each_wanted_entrys_task_hash_origin_and_report(self):
        got = self.restore()
        self.assertEqual(got['missing'], [])
        self.assertEqual(got['entries'], sorted(
            [{'task': t, 'hash': h, 'origin': ORIGIN, 'report': green_report()} for t, h in self.name.items()],
            key=lambda e: e['task']))

    def test_it_changes_nothing_in_the_store(self):
        before = {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.store.rglob('*') if p.is_file()}
        self.restore()
        self.assertEqual({str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.store.rglob('*') if p.is_file()}, before)

    def test_an_entry_it_does_not_have_is_named_as_missing_not_skipped(self):
        spec = {'store': str(self.store), 'profile': PROFILE, 'wanted': [[TEST, hash_of(99)]]}
        got = self.promote.restore(spec)
        self.assertEqual((got['entries'], [m['task'] for m in got['missing']]), ([], [TEST]))
        self.assertEqual(got['missing'][0]['hash'], hash_of(99))
        self.assertIn('no archive', got['missing'][0]['reason'])

    def test_evidence_without_its_archive_is_never_used(self):
        (self.store / 'turbo' / PROFILE / f'{self.test}.tar.zst').unlink()
        got = self.restore([TEST])
        self.assertEqual([m['task'] for m in got['missing']], [TEST])
        self.assertIn('no archive', got['missing'][0]['reason'])

    def test_evidence_that_is_wrong_in_any_way_is_missing_and_the_others_still_come_back(self):
        cases = {
            'task': lambda b: b.update(task='@s/other#test'),
            'hash': lambda b: b.update(hash=hash_of(77)),
            'schema': lambda b: b.update(schema=3),
            'extra key': lambda b: b.update(extra=1),
            'no report': lambda b: b.pop('report'),
            'red report': lambda b: b['report'].update(success=False),
            'failed test': lambda b: b['report'].update(numFailedTests=1),
            'pending record': lambda b: b['report']['testResults'][0]['assertionResults'].append({'status': 'pending'}),
            'origin': lambda b: b.update(origin={**ORIGIN, 'commit': 'x'}),
            'origin extra': lambda b: b['origin'].update(extra='x'),
            'report is a list': lambda b: b.update(report=[]),
        }
        for label, change in cases.items():
            with self.subTest(case=label):
                self.setUp()
                self.corrupt(TEST, change)
                got = self.restore()
                self.assertEqual([m['task'] for m in got['missing']], [TEST], label)
                self.assertEqual([e['task'] for e in got['entries']], ['@s/db#test:db'])

    def test_a_task_that_is_not_a_test_cannot_be_asked_for_and_its_note_is_not_a_report(self):
        build = self.task(3, BUILD)
        self.summarize()
        self.install()
        with self.assertRaises(self.promote.PromoteError):
            self.promote.restore({'store': str(self.store), 'profile': PROFILE, 'wanted': [[BUILD, build]]})
        got = self.promote.restore({'store': str(self.store), 'profile': PROFILE, 'wanted': [[TEST, build]]})
        self.assertEqual((got['entries'], len(got['missing'])), ([], 1))  # the note is for another task and has no report

    def test_an_archive_with_no_evidence_is_named_as_missing(self):
        self.evidence_path(TEST).unlink()
        got = self.restore([TEST])
        self.assertEqual((got['entries'], [m['task'] for m in got['missing']]), ([], [TEST]))
        self.assertIn('no evidence', got['missing'][0]['reason'])

    def test_evidence_that_is_not_a_regular_file_or_is_oversize_or_not_json_is_missing(self):
        path = self.evidence_path(TEST)
        saved = path.read_bytes()
        outside = self.temp / 'real.json'
        outside.write_bytes(saved)
        path.unlink()
        path.symlink_to(outside)
        self.assertEqual([m['task'] for m in self.restore([TEST])['missing']], [TEST])
        path.unlink()
        os.mkfifo(path)
        self.assertEqual([m['task'] for m in self.restore([TEST])['missing']], [TEST])
        path.unlink()
        path.write_bytes(saved + b' ' * (self.promote.MAX_EVIDENCE + 1 - len(saved)))  # valid JSON, one byte too big
        self.assertEqual([m['task'] for m in self.restore([TEST])['missing']], [TEST])
        path.write_bytes(saved + b' ' * (self.promote.MAX_EVIDENCE - len(saved)))  # and exactly at the limit it is read
        self.assertEqual(self.restore([TEST])['missing'], [])
        text = saved.decode()
        path.write_text(text.replace('{', '{"task": "' + TEST + '", ', 1))  # a repeated key, in an otherwise valid record
        self.assertEqual([m['task'] for m in self.restore([TEST])['missing']], [TEST])
        for body in (b'not json', b'[]', b'{"schema": 1, "schema": 1}', b''):
            path.write_bytes(body)
            self.assertEqual([m['task'] for m in self.restore([TEST])['missing']], [TEST], body)

    def test_the_request_is_validated_before_anything_is_read(self):
        bad = [
            {'wanted': [[TEST, 'zz']]}, {'wanted': [['a b', hash_of(1)]]}, {'wanted': [['@s/web#build', hash_of(1)]]},
            {'wanted': [[TEST, hash_of(1)], [TEST, hash_of(2)]]}, {'wanted': [[TEST]]}, {'wanted': 'x'},
            {'wanted': [[TEST, hash_of(1), 'x']]}, {'wanted': [[7, hash_of(1)]]},
            {'wanted': [[f'@s/p{i}#test', hash_of(i)] for i in range(65)]}, {'profile': '../x'}, {'profile': 'A' * 16},
        ]
        for change in bad:
            with self.subTest(change=str(change)[:60]), self.assertRaises(self.promote.PromoteError):
                self.promote.restore({'store': str(self.store), 'profile': PROFILE, 'wanted': [], **change})
        self.assertEqual(self.promote.restore({'store': str(self.store), 'profile': PROFILE, 'wanted': []}),
                         {'entries': [], 'missing': []})

    def test_exactly_64_may_be_asked_for(self):
        wanted = [[f'@s/p{i}#test', hash_of(1000 + i)] for i in range(64)]
        got = self.promote.restore({'store': str(self.store), 'profile': PROFILE, 'wanted': wanted})
        self.assertEqual(len(got['missing']), 64)

    def test_a_store_that_is_not_private_or_a_symlinked_one_is_an_error_not_an_answer(self):
        self.store.chmod(0o755)
        with self.assertRaises(self.promote.PromoteError):
            self.restore()
        self.store.chmod(0o700)
        (self.temp / 'alias').symlink_to(self.store, target_is_directory=True)
        with self.assertRaises(self.promote.PromoteError):
            self.promote.restore({'store': str(self.temp / 'alias'), 'profile': PROFILE, 'wanted': []})

    def test_a_symlinked_turbo_or_evidence_directory_is_never_followed(self):
        outside = self.temp / 'elsewhere'
        outside.mkdir()
        for name in ('turbo', 'evidence'):
            with self.subTest(directory=name):
                self.setUp()
                moved = self.store / name
                (self.temp / f'saved-{name}').mkdir(exist_ok=True)
                subprocess.run(['cp', '-a', str(moved), str(outside / name)], check=True)
                subprocess.run(['rm', '-rf', str(moved)], check=True)
                moved.symlink_to(outside / name, target_is_directory=True)
                got = self.restore()
                self.assertEqual(got['entries'], [])
                self.assertEqual(len(got['missing']), 2)

    def test_the_total_it_returns_is_bounded(self):
        with patch.object(self.promote, 'MAX_RESTORE', 50), self.assertRaises(self.promote.PromoteError):
            self.restore()

    def test_through_a_real_process_as_the_worker_runs_it(self):
        spec = {'store': str(self.store), 'profile': PROFILE, 'wanted': [[TEST, self.test]]}
        done = subprocess.run([sys.executable, '-I', '-B', '-c', PROMOTE.read_text(), 'restore', json.dumps(spec)],
                              capture_output=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)['entries'][0]['report'], green_report())
        bad = subprocess.run([sys.executable, '-I', '-B', '-c', PROMOTE.read_text(), 'restore', json.dumps({**spec, 'wanted': 'x'})],
                             capture_output=True, timeout=60, check=False)
        self.assertEqual(bad.returncode, 1)
        self.assertIn('error', json.loads(bad.stderr))


if __name__ == '__main__':
    unittest.main()
