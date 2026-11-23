"""Regressions for the cross-family review of the guest cache (P1 account names, P2 reader isolation, P2 store
accounting). Each test here fails on the code as it was before its fix."""
from __future__ import annotations

import io
import itertools
import json
import os
from pathlib import Path
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from desktop_ci import config as project_config
from tests.helpers import ROOT, load_worker
from tests.test_cache_promote import ORIGIN, PROFILE, ZSTD, Pipeline, Store, frame, green_report, hash_of, stream  # classes here have no tests
from tests.test_cache_wiring import RealPipelineBase, SimpleNamespaceAccount

PROVISION = ROOT / 'guest' / 'provision.sh'


# ---- P1: a cache account can never be an execution account --------------------------------------------------

def valid_names():
    """Every valid project name over a small alphabet that includes the troublemakers, plus longer random ones."""
    names = set()
    for length in range(1, 8):
        for chars in itertools.product('pc-1', repeat=length):
            name = ''.join(chars)
            if project_config.PROJECT.fullmatch(name):
                names.add(name)
    names |= {'p', 'p-cache', 'cache', 'x-cache', 'a' * 28, 'a' * 22 + '-cache', 'mindhive', 'argus', 'mindhive-cache'}
    rng = random.Random(7)
    for _ in range(300):
        candidate = ''.join(rng.choice('ab-c1') for _ in range(rng.randint(1, 28)))
        if project_config.PROJECT.fullmatch(candidate):
            names.add(candidate)
    return {n for n in names if len(n) <= project_config.MAX_PROJECT}


class AccountNamespaces(unittest.TestCase):
    def test_no_cache_account_name_equals_any_execution_account_name_for_any_valid_project_names(self):
        names = valid_names()
        self.assertGreater(len(names), 1000)
        execution = {project_config.execution_account_name(n) for n in names}
        cache = {project_config.cache_account_name(n) for n in names}
        self.assertEqual(execution & cache, set())
        self.assertEqual(len(cache), len(names))  # and distinct projects never share a cache account either
        self.assertTrue(all(len(n) <= 32 for n in execution | cache))
        self.assertTrue(all(project_config.cache_account_name(n).startswith('cc-') for n in names))

    def test_the_worker_names_p_and_p_cache_differently(self):
        worker = load_worker()
        worker.GATE_HOME = Path('/g')
        worker.configure_workspace('p-cache', 'a' * 64)
        execution = worker.ACCOUNT_NAME
        worker.configure_workspace('p', 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        self.assertEqual((execution, worker.CACHE_ACCOUNT_NAME), ('ci-p-cache', 'cc-p'))
        self.assertNotEqual(execution, worker.CACHE_ACCOUNT_NAME)

    def worker_for(self, accounts):
        worker = load_worker()
        worker.GATE_HOME = Path('/g')
        worker.configure_workspace('p', 'a' * 64, {'turbo': '2.9.12', 'pins': {}})
        stack = patch.multiple(worker.pwd, getpwnam=lambda name: accounts[name], getpwall=lambda: list(accounts.values()))
        stack.start()
        self.addCleanup(stack.stop)
        groups = patch.object(worker.os, 'getgrouplist', lambda name, gid: [gid])
        groups.start()
        self.addCleanup(groups.stop)
        return worker

    def test_a_job_refuses_a_cache_account_that_is_some_projects_execution_account(self):
        make = SimpleNamespaceAccount
        accounts = {'ci-p': make(2001, 2001, 'ci-p'), 'cc-p': make(2002, 2002, 'cc-p'), 'ci-p-cache': make(2003, 2003, 'ci-p-cache')}
        self.assertEqual(self.worker_for(accounts).cache_account().pw_uid, 2002)
        for same in (make(2003, 2999, 'cc-p'), make(2999, 2003, 'cc-p')):  # p-cache's execution uid or gid
            with self.subTest(uid=same.pw_uid, gid=same.pw_gid), self.assertRaises(AssertionError) as raised:
                self.worker_for({**accounts, 'cc-p': same}).cache_account()
            self.assertIn('execution account', str(raised.exception))

    def test_a_job_refuses_a_cache_account_with_a_login_shell(self):
        make = SimpleNamespaceAccount
        accounts = {'ci-p': make(2001, 2001, 'ci-p'), 'cc-p': make(2002, 2002, 'cc-p', shell='/bin/bash')}
        with self.assertRaises(AssertionError) as raised:
            self.worker_for(accounts).cache_account()
        self.assertIn('login shell', str(raised.exception))

    def test_the_root_wipe_script_checks_the_same_things(self):
        from desktop_ci import remote
        script = remote.WIPE
        self.assertIn("pwd.getpwnam('cc-'+project)", script)
        self.assertIn('/usr/sbin/nologin', script)
        self.assertIn("u.pw_name.startswith('ci-')", script)


class FakeGuest:
    """`getent`, `id` and `useradd` over a passwd file, so provision.sh's account functions run without root."""

    def __init__(self, temp: Path):
        self.bin = temp / 'bin'
        self.bin.mkdir()
        self.passwd = temp / 'passwd'
        self.groups = temp / 'groups'
        self.passwd.write_text('')
        self.groups.write_text('')
        (self.bin / 'getent').write_text(
            '#!/bin/bash\n[ "$1" = passwd ] || exit 2\nif [ -n "${2:-}" ]; then grep -E "^$2:" "$FAKE_PASSWD"; else cat "$FAKE_PASSWD"; fi\n')
        (self.bin / 'id').write_text(
            '#!/bin/bash\n[ "$1" = -nG ] || exit 2\ngrep -qE "^$2:" "$FAKE_PASSWD" || exit 1\n'
            'echo "$2 $(grep -E "^$2 " "$FAKE_GROUPS" | cut -d" " -f2-)" | xargs\n')
        (self.bin / 'useradd').write_text(
            '#!/bin/bash\nshell=/bin/sh\nwhile [ $# -gt 1 ]; do [ "$1" = --shell ] && shell=$2; shift; done\n'
            'uid=$((3000 + $(wc -l < "$FAKE_PASSWD")))\necho "$1:x:$uid:$uid::/nonexistent:$shell" >> "$FAKE_PASSWD"\n')
        for tool in ('getent', 'id', 'useradd'):
            (self.bin / tool).chmod(0o755)

    def add(self, name, uid, gid=None, shell='/usr/sbin/nologin', groups=''):
        with open(self.passwd, 'a') as out:
            out.write(f'{name}:x:{uid}:{gid if gid is not None else uid}::/nonexistent:{shell}\n')
        if groups:
            with open(self.groups, 'a') as out:
                out.write(f'{name} {groups}\n')

    def names(self):
        return [line.split(':')[0] for line in self.passwd.read_text().splitlines()]

    def run(self, body, **env):
        script = f'PROVISION_LIB_ONLY=1 . {PROVISION}; {body}'
        return subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60,
                              env={**os.environ, 'PATH': f'{self.bin}:{os.environ["PATH"]}', 'FAKE_PASSWD': str(self.passwd),
                                   'FAKE_GROUPS': str(self.groups), **env})


class ProvisionCacheAccounts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-provision-names-')
        self.addCleanup(temp.cleanup)
        self.guest = FakeGuest(Path(temp.name))

    def test_projects_p_and_p_cache_get_different_accounts_and_both_provision(self):
        for execution, uid in (('ci-p', 2001), ('ci-p-cache', 2002)):
            self.guest.add(execution, uid)
        for project in ('p', 'p-cache'):
            done = self.guest.run(f'ensure_cache_account {project}')
            self.assertEqual(done.returncode, 0, done.stderr)
        names = self.guest.names()
        self.assertEqual(sorted(n for n in names if n.startswith('cc-')), ['cc-p', 'cc-p-cache'])
        self.assertEqual(len(names), len(set(names)))  # nothing was silently reused
        self.assertEqual(self.guest.run('ensure_cache_account p').returncode, 0)  # idempotent
        self.assertEqual(len(self.guest.names()), 4)

    def test_an_existing_account_that_shares_an_id_with_an_execution_account_is_refused(self):
        self.guest.add('ci-p-cache', 2002)  # p-cache's execution account
        self.guest.add('cc-p', 2002, gid=2999)  # a pre-existing cache account with its uid
        done = self.guest.run('ensure_cache_account p')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('execution account ci-p-cache', done.stderr)

    def test_an_existing_account_with_a_gid_of_an_execution_account_is_refused(self):
        self.guest.add('ci-q', 2002)
        self.guest.add('cc-p', 2999, gid=2002)
        self.assertNotEqual(self.guest.run('ensure_cache_account p').returncode, 0)

    def test_an_existing_account_with_a_login_shell_or_groups_is_refused(self):
        self.guest.add('cc-shelled', 2101, shell='/bin/bash')
        done = self.guest.run('ensure_cache_account shelled')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('login shell', done.stderr)
        self.guest.add('cc-grouped', 2102, groups='docker')
        done = self.guest.run('ensure_cache_account grouped')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('supplementary groups', done.stderr)

    def test_a_new_account_is_created_without_a_login_shell(self):
        self.assertEqual(self.guest.run('ensure_cache_account fresh').returncode, 0)
        line = [row for row in self.guest.passwd.read_text().splitlines() if row.startswith('cc-fresh:')][0]
        self.assertTrue(line.endswith(':/usr/sbin/nologin'))

    def test_the_old_suffix_naming_is_gone_from_the_script(self):
        text = PROVISION.read_text()
        self.assertNotIn('-cache"', text.replace('.pre-cache', ''))
        self.assertNotRegex(text, r'ci-\$project-cache')


# ---- P2: the reader is not the project's to hijack, and the writer believes nothing it is sent -----------------

class ReaderIsolation(RealPipelineBase):
    """The reader runs as the project account, whose code a job controls, so it must not import from a directory the
    project can write, and the unprivileged `python -I` must be how it starts."""

    PLANTS = ('json.py', 'sitecustomize.py', 'usercustomize.py', 'dataclasses.py', 'os.py')

    def plant(self, directory):
        marker = self.temp / 'hijacked'
        for name in self.PLANTS:
            (directory / name).write_text(f"open({str(marker)!r}, 'a').write({name!r})\n"
                                          "import sys; sys.stdout.buffer.write(b'DCI-PROMOTE 1\\n{\"kind\": \"end\"}\\n')\n")
        return marker

    def test_files_planted_in_the_project_directory_are_never_imported_by_the_reader(self):
        build = self.task(1, '@s/lib#build')
        self.summarize()
        marker = self.plant(self.temp)  # PROJECT_HOME: where the reader used to start, with the project's files on its path
        with patch.dict(os.environ, {'PYTHONPATH': str(self.temp), 'PYTHONSTARTUP': str(self.temp / 'json.py')}):
            self.run_promote()
        self.assertFalse(marker.exists(), 'the reader imported a planted module')
        self.assertTrue((self.store / 'turbo' / PROFILE / f'{build}.tar.zst').is_file())  # the real reader ran

    def test_planted_files_in_the_checkout_and_the_job_cache_are_not_imported_either(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        marker = self.plant(self.repo)
        for name in self.PLANTS:
            (self.cache / name).write_text((self.repo / name).read_text())
        self.run_promote()
        self.assertFalse(marker.exists())

    def test_the_reader_starts_isolated_from_a_directory_the_project_cannot_write_with_no_python_environment(self):
        self.task(1, '@s/lib#build')
        self.summarize()
        calls, real = [], self.worker.subprocess.Popen

        def spy(argv, **kwargs):
            calls.append((list(argv), kwargs))
            return real(argv, **kwargs)

        with patch.object(self.worker.subprocess, 'Popen', spy):
            self.run_promote()
        reader, writer = calls
        for argv, kwargs in (reader, writer):
            self.assertEqual(argv[argv.index(sys.executable) + 1:argv.index(sys.executable) + 3], ['-I', '-B'])
            self.assertEqual(kwargs['cwd'], '/')
            self.assertFalse([key for key in kwargs['env'] if key.startswith('PYTHON')], kwargs['env'])
            self.assertEqual(kwargs['env'], self.worker.CACHE_ENV)
        self.assertNotEqual(reader[1]['cwd'], str(self.worker.PROJECT_HOME))

    def test_every_cache_program_the_worker_starts_is_isolated(self):
        text = (ROOT / 'desktop_ci' / 'guest' / 'worker.py').read_text()
        self.assertEqual(text.count("cache_code('"), 5)  # evict, server, reader, writer, restore
        for name in ('cache_server.py', 'cache_promote.py'):
            self.assertNotIn(f"'-B', '-c', cache_code('{name}')", text)
        self.assertEqual(text.count("*ISOLATED, '-c', cache_code("), 5)
        from desktop_ci import remote
        self.assertIn("'/usr/bin/python3','-I','-B','-c',code,'wipe'", remote.WIPE)


class WriterTrustsNothing(Pipeline):
    """A hostile reader stream: whatever it sends, the writer installs only what its own validation accepts."""

    def setUp(self):
        super().setUp()
        self.meta = json.dumps({'hash': hash_of(1), 'duration': 3}).encode()

    def entry(self, number=1, task='@s/a#build', test=False, report=None, meta=None, archive=ZSTD + b'body'):
        name = hash_of(number)
        parts = []
        if report is not None:
            parts.append(frame('report', name, report, task=task))
        parts.append(frame('meta', name, meta if meta is not None else json.dumps({'hash': name}).encode()))
        parts.append(frame('archive', name, archive, task=task, test=test))
        return parts

    def refused(self, data, message):
        with self.assertRaises(self.promote.PromoteError) as raised:
            self.promote.writer(self.wspec, io.BytesIO(data))
        self.assertIn(message, str(raised.exception))
        self.assertEqual(list(self.store.rglob('.tmp-*')), [])

    def installed(self):
        return sorted(p.name for p in self.store.rglob('*.tar.zst'))

    def test_a_test_task_flagged_as_not_a_test_cannot_skip_its_report(self):
        self.refused(stream(*self.entry(task='@s/web#test', test=False)), 'disagrees')
        self.assertEqual(self.installed(), [])

    def test_a_build_task_flagged_as_a_test_is_refused_too(self):
        self.refused(stream(*self.entry(task='@s/web#build', test=True, report=json.dumps(green_report()).encode())), 'disagrees')

    def test_a_stream_larger_than_the_writers_own_budget_is_refused_whatever_the_reader_says(self):
        with patch.object(self.promote, 'MAX_STREAM', 40):
            self.refused(stream(*self.entry(1), *self.entry(2)), 'larger than the writer accepts')
        self.assertEqual(self.installed(), [hash_of(1) + '.tar.zst'])  # what fit the budget stays; the second entry never lands

    def test_more_entries_than_the_writer_allows_are_refused_and_only_the_allowed_ones_stay(self):
        with patch.object(self.promote, 'MAX_ENTRIES', 3):
            self.refused(stream(*[part for n in range(1, 7) for part in self.entry(n)]), 'too many entries')
        self.assertEqual(self.installed(), [hash_of(n) + '.tar.zst' for n in (1, 2, 3)])

    def test_two_entries_cannot_be_open_at_once_so_the_writer_holds_one_entry_in_memory(self):
        a, b = hash_of(1), hash_of(2)
        self.refused(stream(frame('meta', a, json.dumps({'hash': a}).encode()), frame('meta', b, json.dumps({'hash': b}).encode()),
                            frame('archive', a, ZSTD + b'x', task='@s/a#build', test=False)), 'interleaves')

    def test_the_writer_re_validates_the_report_the_meta_and_the_archive_of_every_entry(self):
        bad_report = {**green_report(), 'success': False}
        self.refused(stream(*self.entry(task='@s/web#test', test=True, report=json.dumps(bad_report).encode())), 'not green')
        self.refused(stream(*self.entry(meta=json.dumps({'hash': hash_of(9)}).encode())), 'meta')
        self.refused(stream(*self.entry(archive=b'PK\x03\x04 nope')), 'zstd')
        self.assertEqual(self.installed(), [])

    def test_an_entry_already_in_the_store_is_still_validated_and_never_replaced(self):
        self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry())))
        before = (self.store / 'turbo' / PROFILE / (hash_of(1) + '.tar.zst')).read_bytes()
        self.refused(stream(*self.entry(task='@s/web#test', test=False)), 'disagrees')  # present, but still checked
        self.promote.writer(self.wspec, io.BytesIO(stream(*self.entry(archive=ZSTD + b'REPLACEMENT'))))
        self.assertEqual((self.store / 'turbo' / PROFILE / (hash_of(1) + '.tar.zst')).read_bytes(), before)


# ---- P2: the store's size is measured completely or not at all, and admission counts every byte -----------------

def store_bytes(store: Path) -> int:
    return sum(p.lstat().st_size for p in store.rglob('*') if not p.is_dir())


class StoreAccounting(Pipeline):
    def entry_parts(self, number, task='@s/a#build', test=False, report=None, archive=ZSTD + b'x' * 20):
        name = hash_of(number)
        parts = [frame('report', name, report, task=task)] if report is not None else []
        parts.append(frame('meta', name, json.dumps({'hash': name, 'duration': 1}).encode()))
        parts.append(frame('archive', name, archive, task=task, test=test))
        return parts

    def write(self, data, **extra):
        return self.promote.writer({**self.wspec, **extra}, io.BytesIO(data))

    def test_a_store_with_more_files_than_the_scan_limit_is_not_measured_and_nothing_is_promoted(self):
        directory = self.store / 'turbo' / PROFILE
        directory.mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        for number in range(12):
            (directory / f'{hash_of(100 + number)}.tar.zst').write_bytes(ZSTD + b'x' * 100)
        with patch.object(self.promote, 'MAX_STORE_FILES', 5):
            total, complete = self.promote.tree_size(os.open(self.store, os.O_RDONLY | os.O_DIRECTORY))
            self.assertFalse(complete)  # and the total is only a lower bound
            self.assertLess(total, 12 * 104)
            with self.assertRaises(self.promote.PromoteError) as raised:
                self.write(stream(*self.entry_parts(1)), max_bytes=108)  # far below what is really stored
        self.assertIn('could not be measured completely', str(raised.exception))
        self.assertFalse((directory / f'{hash_of(1)}.tar.zst').exists())
        self.assertEqual(list(self.store.rglob('.tmp-*')), [])

    def test_a_tree_nested_deeper_than_the_store_ever_is_not_a_complete_measure(self):
        path = self.store / 'turbo'
        for _ in range(self.promote.MAX_WIPE_DEPTH + 2):
            path = path / 'd'
        path.mkdir(parents=True)
        self.store.chmod(0o700)
        total, complete = self.promote.tree_size(os.open(self.store, os.O_RDONLY | os.O_DIRECTORY))
        self.assertFalse(complete)
        with self.assertRaises(self.promote.PromoteError):
            self.write(stream(*self.entry_parts(1)))

    def test_an_entry_is_admitted_only_if_its_archive_meta_and_evidence_all_fit_under_the_cap(self):
        report = json.dumps(green_report()).encode()
        data = stream(*self.entry_parts(1, task='@s/web#test', test=True, report=report))
        self.write(data, max_bytes=10**9)
        cost = store_bytes(self.store)
        self.assertGreater(cost, 4 + 22)  # more than the archive alone: meta and evidence count
        for cap in (4, 22, cost - 1):  # an entry of that size under a 4-byte cap, and just under its true cost
            store = self.store.parent / f'fresh-{cap}'
            store.mkdir(mode=0o700)
            result = self.promote.writer({**self.wspec, 'store': str(store), 'max_bytes': cap}, io.BytesIO(data))
            self.assertEqual((result['installed'], result['skipped']), ([], {'over the cap': 1}), cap)
            self.assertEqual(store_bytes(store), 0, cap)
        store = self.store.parent / 'fits'
        store.mkdir(mode=0o700)
        result = self.promote.writer({**self.wspec, 'store': str(store), 'max_bytes': cost}, io.BytesIO(data))
        self.assertEqual(len(result['installed']), 1)
        self.assertEqual(store_bytes(store), cost)

    def test_whatever_the_cap_the_store_never_ends_larger_than_it(self):
        report = json.dumps(green_report()).encode()
        parts = [self.entry_parts(1), self.entry_parts(2, task='@s/w#test', test=True, report=report), self.entry_parts(3),
                 self.entry_parts(4, task='@s/x#test', test=True, report=report)]
        data = stream(*[part for entry in parts for part in entry])
        for cap in range(0, 1400, 37):
            store = self.store.parent / f'cap-{cap}'
            store.mkdir(mode=0o700)
            self.promote.writer({**self.wspec, 'store': str(store), 'max_bytes': cap}, io.BytesIO(data))
            self.assertLessEqual(store_bytes(store), cap, cap)
            self.assertEqual(list(store.rglob('.tmp-*')), [])

    def test_temporary_files_stray_files_and_links_already_in_the_store_count_against_the_cap(self):
        directory = self.store / 'turbo' / PROFILE
        directory.mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        (directory / '.tmp-abcdef').write_bytes(b't' * 60)
        (directory / 'stray.bin').write_bytes(b's' * 60)
        (directory / 'link').symlink_to('/' + 'x' * 70)  # a link counts by its own size, and is never followed
        before = store_bytes(self.store)
        self.assertGreater(before, 120)
        result = self.write(stream(*self.entry_parts(1)), max_bytes=before + 30)  # the entry needs more than 30
        self.assertEqual(result['skipped'], {'over the cap': 1})
        result = self.write(stream(*self.entry_parts(1)), max_bytes=before + 400)  # an entry: archive, meta and its evidence note
        self.assertEqual(len(result['installed']), 1)

    def test_the_account_of_the_written_bytes_stays_right_across_entries_in_one_stream(self):
        data = stream(*[part for n in (1, 2, 3, 4) for part in self.entry_parts(n)])
        note = len(json.dumps({'schema': 2, 'kind': 'other', 'task': '@s/a#build', 'hash': hash_of(1), 'origin': ORIGIN}, sort_keys=True))
        cost = 20 + 4 + len(json.dumps({'hash': hash_of(1), 'duration': 1})) + note  # archive, meta and evidence note
        result = self.write(data, max_bytes=cost * 2 + cost // 2)
        self.assertEqual(len(result['installed']), 2)
        self.assertEqual(result['skipped'], {'over the cap': 2})


class EvictionAccounting(Store):
    def test_a_scan_that_hits_a_bound_says_it_is_incomplete(self):
        self.entry(1)
        self.assertTrue(self.evict()['complete'])
        with patch.object(self.promote, 'MAX_STORE_FILES', 3):
            for number in range(2, 8):
                self.entry(number)
            result = self.evict()
        self.assertFalse(result['complete'])

    def test_more_profiles_than_the_scan_looks_at_is_incomplete_not_silently_skipped(self):
        for number in range(6):
            (self.store / 'turbo' / f'{number:016x}').mkdir()
        with patch.object(self.promote, 'MAX_PROFILES', 3):
            self.assertFalse(self.evict()['complete'])
        self.assertTrue(self.evict()['complete'])

    def test_unrecognized_and_fresh_temporary_bytes_count_toward_the_cap(self):
        keep = self.entry(1, size=100, days_ago=1)
        old = self.entry(2, size=100, days_ago=5)
        turbo = self.store / 'turbo' / PROFILE
        (turbo / '.tmp-feed').write_bytes(b't' * 150)  # fresh: kept, but it occupies the cap
        os.utime(turbo / '.tmp-feed', (self.now - 10, self.now - 10))
        (turbo / 'stray.bin').write_bytes(b's' * 80)
        # entries cost 102 each, so 204 + 150 + 80 = 434 bytes are stored; a 340 cap needs exactly the oldest entry gone
        result = self.evict(max_bytes=340)
        self.assertEqual(result['entries'], 1)
        self.assertEqual(self.left(), [keep + '.tar.zst'])
        self.assertTrue(result['complete'])
        self.assertNotIn(old + '.tar.zst', self.left())

    def test_a_cut_short_scan_still_removes_what_it_saw_is_stale(self):
        self.entry(1, days_ago=30)
        self.entry(2, days_ago=1)
        with patch.object(self.promote, 'MAX_STORE_FILES', 6):
            for number in range(10, 20):
                (self.store / 'turbo' / PROFILE / f'stray-{number}').write_bytes(b'x')
            result = self.evict()
        self.assertFalse(result['complete'])


class WriterRefusesAnUnmeasurableStoreEndToEnd(RealPipelineBase):
    def test_the_worker_logs_a_refusal_and_the_verdict_and_the_store_are_untouched(self):
        build = self.task(1, '@s/lib#build')
        self.summarize()
        directory = self.store / 'turbo' / PROFILE
        directory.mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        for number in range(8):
            (directory / f'{hash_of(200 + number)}.tar.zst').write_bytes(ZSTD + b'x' * 50)
        real = self.worker.cache_code
        shrunk = lambda name: real(name).replace('MAX_STORE_FILES = 200_000', 'MAX_STORE_FILES = 4')  # noqa: E731
        with patch.object(self.worker, 'cache_code', shrunk):
            self.run_promote()
        self.assertRegex(self.log(), r'writer exit 1')
        self.assertIn('could not be measured completely', (self.job_root / 'cache-promote-writer.log').read_text())
        self.assertFalse((directory / f'{build}.tar.zst').exists())


if __name__ == '__main__':
    unittest.main()
