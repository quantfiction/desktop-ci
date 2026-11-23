"""The host-side cache ledger (desktop_ci/ledger.py): its entry, its atomic writes, its decision, its lifecycle."""
from __future__ import annotations

import calendar
import copy
import json
import os
import random
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop_ci import config as project_config
from desktop_ci import ledger
from desktop_ci.ledger import GREEN_CONFIRMED, GREEN_UNCONFIRMED, RED, UNKNOWN, Decision, GitProbe, Ledger, LedgerError
from tests import golden_harness as harness

IDENTITY = project_config.cache_identity('demo', {'node': '24.19.0'}, '2.9.12')
H = lambda n: f'{n:040x}'
J = lambda n: f'{n:032x}'
COUNTS = {'@s+web#test.json': 4, '@s+db#test:db.json': 3}


def green(n=1, *, cache='used', counts=None, tree=None, finished_at='2026-11-17T01:00:00Z'):
    return ledger.green_record(commit=H(n), tree=tree or H(1000 + n), job_id=J(n), cache=cache, tests_passed=7,
                               report_counts=counts or COUNTS, finished_at=finished_at)


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ledger-test-')
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'state' / 'desktop-ci'
        self.state.mkdir(parents=True)

    def ledger(self, project='demo', identity=IDENTITY):
        return Ledger(project, identity, self.state)

    def raw(self):
        return json.loads((self.state / 'ledger' / 'demo.json').read_text())

    def put(self, data):
        (self.state / 'ledger').mkdir(exist_ok=True, mode=0o700)
        (self.state / 'ledger' / 'demo.json').write_text(data if isinstance(data, str) else json.dumps(data))

    def good(self, **change):
        data = {'schema': 1, 'project': 'demo', 'identity': IDENTITY, 'state_dir': os.path.realpath(self.state),
                'green': green(1), 'history': [green(1)], 'pending': None, 'distrusted': None}
        data.update(change)
        return data


class Entry(Case):
    def test_a_new_ledger_is_absent_and_says_so(self):
        led = self.ledger()
        self.assertEqual((led.data, led.note), (None, 'no ledger'))

    def test_the_path_is_per_project_under_the_state_directory(self):
        self.assertEqual(self.ledger().path, Path(os.path.realpath(self.state)) / 'ledger' / 'demo.json')
        self.assertEqual(self.ledger('other-project').path.name, 'other-project.json')
        for bad in ('../x', 'A', '', 'a/b', 'x' * 65, '-a'):
            with self.subTest(project=bad), self.assertRaises(LedgerError):
                Ledger(bad, IDENTITY, self.state)

    def test_the_state_directory_is_the_one_the_machine_lock_uses(self):
        from desktop_ci import remote
        with patch.dict(os.environ, {'XDG_STATE_HOME': '/some/state'}):
            self.assertEqual(ledger.state_dir(), remote.lock_paths([])[0].parent)
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'home', lambda: Path('/home/x')):
            self.assertEqual(ledger.state_dir(), remote.lock_paths([])[0].parent)

    def test_a_written_ledger_has_the_documented_entry_and_modes(self):
        led = self.ledger()
        led.begin(J(5), H(5), True)
        led.settle(GREEN_CONFIRMED, forced=True, green=green(5, cache='forced'))
        data = self.raw()
        self.assertEqual(sorted(data), ['distrusted', 'green', 'history', 'identity', 'pending', 'project', 'schema', 'state_dir'])
        self.assertEqual((data['schema'], data['project'], data['identity'], data['state_dir']),
                         (1, 'demo', IDENTITY, os.path.realpath(self.state)))
        self.assertEqual(sorted(data['green']), ['cache', 'commit', 'finished_at', 'job_id', 'report_counts', 'tests_passed', 'tree'])
        self.assertEqual(stat.S_IMODE((self.state / 'ledger').stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / 'ledger' / 'demo.json').stat().st_mode), 0o600)
        self.assertEqual(self.ledger().data, data)  # and a fresh read gets it back

    def test_green_records_are_sorted_and_validated(self):
        self.assertEqual(list(green(1, counts={'b.json': 1, 'a.json': 2})['report_counts']), ['a.json', 'b.json'])
        led = self.ledger()
        for bad in ({'commit': 'x'}, {'tree': 'F' * 40}, {'job_id': 'j'}, {'finished_at': 'now'}, {'cache': 'maybe'},
                    {'tests_passed': -1}, {'tests_passed': True}, {'report_counts': {'a b.json': 1}},
                    {'report_counts': {'a.json': -1}}, {'report_counts': []}, {'extra': 1}):
            with self.subTest(bad=bad), self.assertRaises(LedgerError):
                led.settle(GREEN_CONFIRMED, forced=True, green={**green(1), **bad})
        with self.assertRaises(LedgerError):
            led.settle(GREEN_CONFIRMED, forced=True, green=None)
        with self.assertRaises(LedgerError):
            led.settle('maybe', forced=True)


class ReadingNeverRaises(Case):
    def absent(self, note_part):
        led = self.ledger()
        self.assertIsNone(led.data)
        self.assertIn(note_part, led.note)
        return led

    def test_a_good_ledger_is_read(self):
        self.put(self.good())
        self.assertEqual(self.ledger().data['green']['commit'], H(1))

    def test_corrupt_oversized_duplicate_key_and_wrong_shape_are_absent(self):
        self.put('{not json')
        self.absent('not valid JSON')
        self.put('{"schema": 1, "schema": 1}')
        self.absent('not valid JSON')
        self.put('{"a": NaN}')
        self.absent('not valid JSON')
        self.put(' ' * (ledger.MAX_BYTES + 1))
        self.absent('too large')
        self.put('[]')
        self.absent('wrong fields')
        self.put(self.good(extra=1))
        self.absent('wrong fields')
        data = self.good()
        del data['pending']
        self.put(data)
        self.absent('wrong fields')

    def test_other_schema_project_identity_and_a_moved_ledger_are_absent(self):
        self.put(self.good(schema=2))
        self.absent('another schema')
        self.put(self.good(project='other'))
        self.absent('another project')
        self.put(self.good(identity='0' * 64))
        self.absent('another toolchain')
        self.put(self.good(state_dir='/somewhere/else/desktop-ci'))
        self.absent('copied or moved')

    def test_a_copied_ledger_in_another_state_directory_is_absent_there(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        elsewhere = self.state.parent / 'other' / 'desktop-ci'
        (elsewhere / 'ledger').mkdir(parents=True, mode=0o700)
        (elsewhere / 'ledger' / 'demo.json').write_bytes((self.state / 'ledger' / 'demo.json').read_bytes())
        moved = Ledger('demo', IDENTITY, elsewhere)
        self.assertIsNone(moved.data)
        self.assertIn('copied or moved', moved.note)
        self.assertEqual(moved.decide(GitProbe(self.state, []), H(2)).forced, True)

    def test_a_symlink_a_directory_a_fifo_and_a_symlinked_directory_are_absent(self):
        self.put(self.good())
        path = self.state / 'ledger' / 'demo.json'
        real = self.state / 'real.json'
        path.rename(real)
        path.symlink_to(real)
        self.absent('cannot be opened')
        path.unlink()
        path.mkdir()
        self.absent('not a regular file')
        path.rmdir()
        os.mkfifo(path)
        self.absent('not a regular file')  # opened without blocking
        path.unlink()
        moved = self.state / 'ledger-real'
        (self.state / 'ledger').rename(moved)
        (self.state / 'ledger').symlink_to(moved, target_is_directory=True)
        self.absent('directory cannot be opened')

    def test_inconsistent_contents_are_absent(self):
        bad = {
            'history too long': self.good(history=[green(n) for n in range(1, 22)], green=green(1)),
            'base not newest': self.good(green=green(1), history=[green(2), green(1)]),
            'base without history': self.good(green=green(1), history=[]),
            'bad green': self.good(green={**green(1), 'cache': 'x'}, history=[{**green(1), 'cache': 'x'}]),
            'bad pending': self.good(pending={'job_id': 'x', 'commit': H(1), 'started_at': '2026-11-17T01:00:00Z'}),
            'extra pending key': self.good(pending={'job_id': J(1), 'commit': H(1), 'started_at': '2026-11-17T01:00:00Z', 'x': 1}),
            'bad distrust': self.good(distrusted={'reason': 7, 'at': '2026-11-17T01:00:00Z'}),
            'long distrust': self.good(distrusted={'reason': 'x' * 201, 'at': '2026-11-17T01:00:00Z'}),
            'history not list': self.good(history={}),
        }
        for label, data in bad.items():
            with self.subTest(label):
                self.put(data)
                self.assertIsNone(self.ledger().data, label)

    def test_a_ledger_that_cannot_be_read_does_not_raise(self):
        self.put(self.good())
        with patch.object(ledger.os, 'read', side_effect=OSError('x')):
            led = self.ledger()
        self.assertEqual((led.data, led.note), (None, 'the ledger cannot be read'))

    def test_a_bad_ledger_is_replaced_by_the_next_write(self):
        self.put('garbage')
        led = self.ledger()
        led.begin(J(1), H(1), True)
        self.assertEqual(self.ledger().data['pending']['job_id'], J(1))


class AtomicWrites(Case):
    def test_a_failure_before_the_rename_leaves_the_old_ledger_and_no_temp_file(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        before = (self.state / 'ledger' / 'demo.json').read_bytes()
        for target in ('rename', 'fsync'):
            with self.subTest(target=target), patch.object(ledger.os, target, side_effect=OSError('disk')), \
                    self.assertRaises(LedgerError):
                led.distrust('x')
            self.assertEqual((self.state / 'ledger' / 'demo.json').read_bytes(), before)
            self.assertEqual(sorted(p.name for p in (self.state / 'ledger').iterdir()), ['demo.json'])
        self.assertEqual(led.data['distrusted'], None)  # the in-memory ledger did not move either

    def test_the_file_and_then_the_directory_are_synced(self):
        led = self.ledger()
        synced = []
        real = os.fsync
        with patch.object(ledger.os, 'fsync', lambda fd: (synced.append(stat.S_ISDIR(os.fstat(fd).st_mode)), real(fd))):
            led.begin(J(1), H(1), True)
        self.assertEqual(synced, [False, True])  # the file, then its directory after the rename

    def test_a_state_directory_reached_through_a_symlink_is_the_same_unit(self):
        link = self.state.parent / 'link'
        link.symlink_to(self.state, target_is_directory=True)
        self.ledger().begin(J(1), H(1), True)
        through = Ledger('demo', IDENTITY, link)
        self.assertIsNotNone(through.data)
        self.assertEqual(through.path, Path(os.path.realpath(self.state)) / 'ledger' / 'demo.json')

    def test_a_failed_write_never_leaves_a_half_ledger(self):
        led = self.ledger()
        with patch.object(ledger.os, 'rename', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            led.begin(J(1), H(1), True)
        self.assertEqual(list((self.state / 'ledger').iterdir()), [])  # not even a temp file
        self.assertIsNone(self.ledger().data)

    def test_the_ledger_directory_is_created_private_and_a_symlink_for_it_is_refused(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        self.assertEqual(stat.S_IMODE((self.state / 'ledger').stat().st_mode), 0o700)
        outside = self.state.parent / 'outside'
        outside.mkdir()
        (self.state / 'ledger' / 'demo.json').unlink()
        (self.state / 'ledger').rmdir()
        (self.state / 'ledger').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(LedgerError):
            self.ledger().begin(J(2), H(2), True)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_stale_temp_file_name_is_never_followed(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        with patch.object(ledger.secrets, 'token_hex', return_value='feedfeedfeedfeed'):
            target = self.state.parent / 'target'
            target.write_text('precious')
            (self.state / 'ledger' / '.tmp-feedfeedfeedfeed').symlink_to(target)
            with self.assertRaises(LedgerError):
                led.distrust('x')
        self.assertEqual(target.read_text(), 'precious')

    def test_an_oversized_ledger_is_refused_not_written(self):
        led = self.ledger()
        with patch.object(ledger, 'MAX_BYTES', 50), self.assertRaises(LedgerError):
            led.begin(J(1), H(1), True)
        self.assertFalse((self.state / 'ledger' / 'demo.json').exists())


class Repo(Case):
    """A real repository: base, a docs commit, a change to packages/x, a change to packages/y, a head."""

    def setUp(self):
        super().setUp()
        self.repo = self.state.parent / 'repo'
        harness.git(self.state.parent, 'init', '--quiet', '--initial-branch=main', str(self.repo))
        self.commits = {}
        for name, files in (('base', {'packages/x/a.txt': '1', 'packages/y/b.txt': '1', 'docs/r.md': '1'}),
                            ('docs', {'docs/r.md': '2'}), ('x', {'packages/x/a.txt': '2'}), ('y', {'packages/y/b.txt': '2'}),
                            ('head', {'docs/r.md': '3'})):
            for path, text in files.items():
                (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / path).write_text(text)
            harness.git(self.repo, 'add', '-A')
            harness.git(self.repo, 'commit', '--quiet', '-m', name)
            self.commits[name] = harness.git(self.repo, 'rev-parse', 'HEAD')

    def with_base(self, name, **kw):
        led = self.ledger()
        commit = self.commits[name]
        led.settle(GREEN_CONFIRMED, forced=True, green=ledger.green_record(
            commit=commit, tree=harness.git(self.repo, 'rev-parse', commit + '^{tree}'), job_id=J(1), cache='forced',
            tests_passed=7, report_counts=COUNTS, finished_at='2026-11-17T01:00:00Z'))
        return led

    def decide(self, led, commit, paths, **kw):
        return led.decide(GitProbe(self.repo, paths), self.commits.get(commit, commit), **kw)


class Decide(Repo):
    def test_no_ledger_forces(self):
        d = self.decide(self.ledger(), 'head', ['packages/x'])
        self.assertEqual((d.forced, d.reason, d.base), (True, 'no ledger', None))

    def test_a_ledger_that_allows_carrying_does_not_force_for_a_limit_above_zero(self):
        led = self.with_base('base')
        self.assertFalse(self.decide(led, 'docs', [], max_carried=5).forced)
        self.assertFalse(self.decide(led, 'docs', [], max_carried=None).forced)

    def test_the_order_of_the_reasons(self):
        led = self.with_base('base')
        led.distrust('a nightly disagreed')
        led.begin(J(9), self.commits['head'], True)
        self.assertEqual(self.decide(led, 'head', [], requested=True).reason, 'requested')
        self.assertEqual(self.decide(led, 'head', [], max_carried=0).reason,
                         'the profile allows no carried reports (max_carried is 0)')
        self.assertEqual(self.decide(led, 'head', []).reason, 'distrusted: a nightly disagreed')
        led.settle(GREEN_CONFIRMED, forced=True, green=green(2))  # clears distrust and pending
        led.begin(J(9), self.commits['head'], True)
        self.assertEqual(self.decide(led, 'head', []).reason, 'an earlier forced job did not finish cleanly')

    def test_a_forced_path_changed_since_the_base_forces_and_other_changes_do_not(self):
        led = self.with_base('base')
        self.assertEqual(self.decide(led, 'head', ['packages/x']), Decision(True, 'a forced path changed since the base', None))
        self.assertEqual(self.decide(led, 'docs', ['packages/x']), Decision(False, None, self.commits['base']))
        self.assertEqual(self.decide(led, 'head', ['packages/*/a.txt']).forced, True)
        self.assertEqual(self.decide(led, 'head', ['docs', 'packages/y']).forced, True)
        self.assertEqual(self.decide(led, 'head', ['nothing/here']).forced, False)

    def test_without_forced_paths_the_base_alone_lets_a_job_carry(self):
        led = self.with_base('base')
        self.assertEqual(self.decide(led, 'head', []), Decision(False, None, self.commits['base']))

    def test_a_base_after_the_change_does_not_force(self):
        led = self.with_base('x')
        self.assertEqual(self.decide(led, 'head', ['packages/x']).forced, False)
        self.assertEqual(self.decide(led, 'head', ['packages/y']).forced, True)  # y changed after x

    def test_a_base_the_repository_lacks_or_that_is_not_a_commit_forces(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(3))  # H(3) is not in this repository
        self.assertEqual(self.decide(led, 'head', []).reason, 'the base commit is not in this repository')
        led = self.with_base('base')
        tree = harness.git(self.repo, 'rev-parse', self.commits['base'] + '^{tree}')
        led.data['green'] = dict(led.data['green'], commit=tree)
        self.assertEqual(self.decide(led, 'head', []).reason, 'the base commit is not in this repository')

    def test_a_git_failure_forces(self):
        led = self.with_base('base')
        with patch.object(GitProbe, 'changed', return_value=None):
            self.assertEqual(self.decide(led, 'head', ['packages/x']).reason, 'git could not compare the base with this commit')
        for error in (subprocess.TimeoutExpired('git', 1), ledger.source.SnapshotError('x'), OSError('x')):
            with self.subTest(error=type(error).__name__), patch.object(ledger.source, 'git', side_effect=error):
                self.assertIsNone(GitProbe(self.repo, ['packages/x']).changed(self.commits['base'], self.commits['head']))
                self.assertFalse(GitProbe(self.repo, ['packages/x']).has_commit(self.commits['base']))

    def test_a_commit_the_repository_lacks_cannot_be_compared_and_forces(self):
        led = self.with_base('base')
        self.assertEqual(self.decide(led, 'c' * 40, ['packages/x']).forced, True)


NOW = calendar.timegm((2026, 11, 17, 12, 0, 0))
HOUR = 3600


def stamp(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


class Reachable:
    """A probe that finds every commit and sees no forced-path change: only the unforced bound can force."""

    def has_commit(self, commit):
        return True

    def changed(self, base, commit):
        return False


class UnforcedBound(Case):
    """`max_unforced_age_hours` and `max_unforced_greens`: a job is forced when the newest FORCED green in the ledger
    history is older than the age, or when that many greens were recorded after it. No forced green in the history
    forces too (a ledger that cannot show its newest cold run is not trusted). Absent fields change nothing."""

    def history(self, *specs):
        """A ledger of greens, NEWEST FIRST: each spec is (cache mode, age in seconds at NOW)."""
        greens = [ledger.green_record(commit=H(n), tree=H(1000 + n), job_id=J(n), cache=cache, tests_passed=7,
                                      report_counts=COUNTS, finished_at=stamp(NOW - age))
                  for n, (cache, age) in enumerate(specs, start=1)]
        self.put(self.good(green=greens[0] if greens else None, history=greens))
        return self.ledger()

    def decide(self, led, **kw):
        return led.decide(Reachable(), H(99), at=NOW, **kw)

    def after_forced(self, since, age=0, **kw):
        """SINCE unforced greens newer than a forced one that finished AGE seconds ago."""
        led = self.history(*([('used', 0)] * since + [('forced', age)]))
        return self.decide(led, **kw)

    # ---- absent fields change nothing --------------------------------------------------------------------------

    def test_without_the_fields_age_and_count_never_force(self):
        led = self.history(*([('used', 0)] * 19 + [('forced', 400 * 24 * HOUR)]))
        self.assertEqual(self.decide(led), Decision(False, None, H(1)))
        self.assertEqual(self.decide(led, max_unforced_age_hours=None, max_unforced_greens=None), Decision(False, None, H(1)))
        self.assertEqual(self.decide(self.history(('used', 0))), Decision(False, None, H(1)))  # and no forced green at all

    # ---- no forced green in the history ---------------------------------------------------------------------------

    def test_no_forced_green_in_the_history_forces_for_either_field(self):
        led = self.history(('used', 0), ('unavailable', 10), ('used', 20))  # `unavailable` is not a cold run either
        for kw in ({'max_unforced_age_hours': 24}, {'max_unforced_greens': 20}, {'max_unforced_age_hours': 24, 'max_unforced_greens': 20}):
            with self.subTest(kw=kw):
                d = self.decide(led, **kw)
                self.assertEqual((d.forced, d.base), (True, None))
                self.assertEqual(d.reason, 'no forced green in the ledger history, so the cache drift cannot be bounded')

    def test_an_empty_history_is_still_the_no_base_reason(self):
        led = self.history()
        self.assertEqual(self.decide(led, max_unforced_age_hours=24).reason, 'no confirmed green base')

    def test_a_forced_green_that_fell_off_the_trimmed_history_forces(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1, cache='forced'))
        for n in range(2, 2 + ledger.MAX_HISTORY):  # twenty more greens push the forced one out
            led.settle(GREEN_CONFIRMED, forced=False, green=green(n))
        self.assertEqual(len(led.data['history']), ledger.MAX_HISTORY)
        self.assertNotIn('forced', [g['cache'] for g in led.data['history']])
        d = led.decide(Reachable(), H(99), at=NOW, max_unforced_greens=ledger.MAX_HISTORY)
        self.assertTrue(d.forced)
        self.assertIn('no forced green', d.reason)

    def test_byte_trimming_only_makes_it_force_sooner(self):
        big = {f'@s+pkg{i:03d}#test:long-name-{"x" * 120}.json': 9 for i in range(64)}  # about 14 KB a green
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1, cache='forced', counts=big))
        for n in range(2, 7):
            led.settle(GREEN_CONFIRMED, forced=False, green=green(n, counts=big))
        kept = len(led.data['history'])
        self.assertLess(kept, 6)  # the forced green (the oldest) was dropped for size
        self.assertTrue(led.decide(Reachable(), H(99), at=NOW, max_unforced_greens=20).forced)

    # ---- the count --------------------------------------------------------------------------------------------------

    def test_the_count_forces_when_that_many_greens_followed_the_forced_one(self):
        for limit in (1, 2, 5, 19, 20):
            with self.subTest(limit=limit):
                self.assertEqual(self.after_forced(limit - 1, max_unforced_greens=limit), Decision(False, None, H(1)))
                d = self.after_forced(limit, max_unforced_greens=limit) if limit < ledger.MAX_HISTORY else None
                if d:
                    self.assertEqual((d.forced, d.reason), (True, f'{limit} greens followed the last forced green (max_unforced_greens is {limit})'))

    def test_exactly_twenty_greens_in_the_history(self):
        carry = self.after_forced(19, max_unforced_greens=20)  # the forced green is the 20th and oldest entry
        self.assertEqual(len(self.ledger().data['history']), 20)
        self.assertEqual(carry, Decision(False, None, H(1)))
        d = self.after_forced(19, max_unforced_greens=19)
        self.assertEqual((d.forced, d.reason), (True, '19 greens followed the last forced green (max_unforced_greens is 19)'))
        full = self.history(*([('used', 0)] * 20))  # twenty greens and none of them forced
        self.assertIn('no forced green', self.decide(full, max_unforced_greens=20).reason)

    def test_only_the_newest_forced_green_counts(self):
        led = self.history(('used', 0), ('used', 0), ('forced', 0), ('used', 0), ('used', 0), ('used', 0), ('forced', 0))
        self.assertFalse(self.decide(led, max_unforced_greens=3).forced)  # two followed the newer forced one
        self.assertTrue(self.decide(led, max_unforced_greens=2).forced)

    def test_a_forced_green_at_the_head_follows_nothing(self):
        self.assertFalse(self.decide(self.history(('forced', 0)), max_unforced_greens=1).forced)
        self.assertFalse(self.decide(self.history(('forced', 0), ('forced', 0)), max_unforced_greens=1).forced)

    # ---- the age -----------------------------------------------------------------------------------------------------

    def test_the_age_boundary_is_exact_and_a_second_older_forces(self):
        limit = 24 * HOUR
        self.assertEqual(self.after_forced(0, age=limit - 1, max_unforced_age_hours=24), Decision(False, None, H(1)))
        self.assertEqual(self.after_forced(0, age=limit, max_unforced_age_hours=24), Decision(False, None, H(1)))  # == is not older
        d = self.after_forced(0, age=limit + 1, max_unforced_age_hours=24)
        self.assertEqual((d.forced, d.base, d.reason),
                         (True, None, 'the newest forced green is older than 24 hours (max_unforced_age_hours is 24)'))

    def test_the_age_is_of_the_newest_forced_green_not_of_the_newest_green(self):
        led = self.history(('used', 0), ('used', 5 * HOUR), ('forced', 30 * HOUR), ('forced', 1))
        self.assertTrue(self.decide(led, max_unforced_age_hours=24).forced)
        led = self.history(('used', 0), ('forced', 2 * HOUR), ('used', 40 * HOUR), ('forced', 50 * HOUR))
        self.assertFalse(self.decide(led, max_unforced_age_hours=24).forced)

    def test_both_fields_either_one_forces_and_the_reason_names_the_one_that_did(self):
        both = {'max_unforced_age_hours': 24, 'max_unforced_greens': 20}
        self.assertFalse(self.after_forced(19, age=24 * HOUR, **both).forced)
        self.assertIn('older than 24 hours', self.after_forced(3, age=24 * HOUR + 1, **both).reason)
        self.assertIn('greens followed', self.after_forced(19, age=60, **{**both, 'max_unforced_greens': 3}).reason)
        only_age = {'max_unforced_age_hours': 24}
        self.assertFalse(self.after_forced(19, age=60, **only_age).forced)  # the count is not checked when it is not set
        self.assertFalse(self.after_forced(0, age=1000 * HOUR, max_unforced_greens=5).forced)  # nor the age

    # ---- the clock ----------------------------------------------------------------------------------------------------

    def test_a_forced_green_a_little_in_the_future_is_not_old(self):
        for ahead in (1, 60, ledger.MAX_FUTURE_SKEW_SECONDS):
            with self.subTest(ahead=ahead):
                self.assertFalse(self.after_forced(0, age=-ahead, max_unforced_age_hours=1).forced)

    def test_a_forced_green_far_in_the_future_forces_instead_of_disabling_the_bound(self):
        d = self.after_forced(0, age=-(ledger.MAX_FUTURE_SKEW_SECONDS + 1), max_unforced_age_hours=24)
        self.assertEqual((d.forced, d.base), (True, None))
        self.assertEqual(d.reason, 'the newest forced green is dated in the future (the clock moved back?)')
        self.assertTrue(self.after_forced(0, age=-1000 * 24 * HOUR, max_unforced_age_hours=24).forced)

    def test_a_future_stamp_counts_only_until_now_passes_it(self):
        led = self.history(('forced', -HOUR))  # dated an hour ahead: not old yet
        self.assertFalse(led.decide(Reachable(), H(99), at=NOW, max_unforced_age_hours=1).forced)
        self.assertFalse(led.decide(Reachable(), H(99), at=NOW + 2 * HOUR, max_unforced_age_hours=1).forced)  # one hour old
        self.assertTrue(led.decide(Reachable(), H(99), at=NOW + 2 * HOUR + 1, max_unforced_age_hours=1).forced)

    def test_an_unreadable_date_forces(self):
        led = self.history(('forced', 0))
        led.data['history'][0] = dict(led.data['history'][0], finished_at='2026-13-45T25:61:61Z')
        d = self.decide(led, max_unforced_age_hours=24)
        self.assertEqual((d.forced, d.reason), (True, 'the newest forced green has a date that cannot be read'))
        self.assertFalse(self.decide(led, max_unforced_greens=5).forced)  # the count alone does not read the date

    def test_now_defaults_to_the_wall_clock(self):
        led = self.history(('forced', 10 * HOUR))
        with patch.object(ledger.time, 'time', return_value=NOW + 20 * HOUR):  # 30 hours after the forced green
            self.assertTrue(led.decide(Reachable(), H(99), max_unforced_age_hours=24).forced)
        with patch.object(ledger.time, 'time', return_value=NOW + 10 * HOUR):
            self.assertFalse(led.decide(Reachable(), H(99), max_unforced_age_hours=24).forced)

    # ---- where it sits among the other reasons -----------------------------------------------------------------------------

    def test_the_other_reasons_come_first_and_the_bound_comes_before_git(self):
        both = {'max_unforced_age_hours': 24, 'max_unforced_greens': 20}
        stale = [('forced', 400 * HOUR)]
        led = self.history(*stale)
        led.distrust('a nightly disagreed')
        self.assertEqual(self.decide(led, **both).reason, 'distrusted: a nightly disagreed')
        led = self.history(*stale)
        led.begin(J(9), H(9), True)
        self.assertEqual(self.decide(led, **both).reason, 'an earlier forced job did not finish cleanly')
        self.assertEqual(self.decide(led, max_carried=0, **both).reason, 'the profile allows no carried reports (max_carried is 0)')
        self.assertEqual(self.decide(led, requested=True, **both).reason, 'requested')
        led = self.history(*stale)
        self.assertIn('older than 24 hours', self.decide(led, **both).reason)
        with patch.object(Reachable, 'has_commit', side_effect=AssertionError('git was asked')):
            self.assertIn('older than 24 hours', self.decide(led, **both).reason)  # no git call to learn it

    def test_when_inside_the_bound_the_git_checks_still_apply(self):
        class Changed(Reachable):
            def changed(self, base, commit):
                return True
        led = self.history(('forced', 60))
        self.assertEqual(led.decide(Changed(), H(99), at=NOW, max_unforced_age_hours=24).reason, 'a forced path changed since the base')


class Lifecycle(Case):
    def test_a_forced_job_leaves_a_pending_marker_before_it_runs_and_a_non_forced_job_does_not(self):
        led = self.ledger()
        led.begin(J(1), H(1), False)
        self.assertFalse((self.state / 'ledger').exists())
        led.begin(J(1), H(1), True)
        self.assertEqual(self.raw()['pending'], {'job_id': J(1), 'commit': H(1), 'started_at': self.raw()['pending']['started_at']})

    def test_a_forced_begin_that_cannot_write_raises(self):
        led = self.ledger()
        with patch.object(ledger.os, 'rename', side_effect=OSError('x')), self.assertRaises(LedgerError):
            led.begin(J(1), H(1), True)

    def test_every_outcome_of_a_forced_job(self):
        def start():
            led = self.ledger()
            led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
            led.distrust('earlier')
            led.begin(J(2), H(2), True)
            return led

        led = start()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(2, cache='forced'))
        d = self.raw()
        self.assertEqual((d['green']['job_id'], d['pending'], d['distrusted'], [g['job_id'] for g in d['history']]),
                         (J(2), None, None, [J(2), J(1)]))
        for outcome in (GREEN_UNCONFIRMED, UNKNOWN):
            with self.subTest(outcome=outcome):
                led = start()
                led.settle(outcome, forced=True)
                d = self.raw()
                self.assertEqual((d['green']['job_id'], d['pending']['job_id'], d['distrusted'] is not None), (J(1), J(2), True))
        led = start()
        led.settle(RED, forced=True, job_id=J(2))
        d = self.raw()
        self.assertEqual((d['green']['job_id'], d['pending'], d['distrusted'] is not None), (J(1), None, True))  # distrust stays

    def test_a_red_forced_job_never_clears_an_earlier_jobs_marker(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        led.begin(J(2), H(2), True)  # an earlier forced job that never finished
        led.begin(J(3), H(3), True)  # the next job is forced because of it; its marker does not replace the older one
        self.assertEqual(self.raw()['pending']['job_id'], J(2))
        led.settle(RED, forced=True, job_id=J(3))
        self.assertEqual(self.raw()['pending']['job_id'], J(2))
        led.settle(RED, forced=True)  # no job id: no marker is anyone's
        self.assertEqual(self.raw()['pending']['job_id'], J(2))
        led.settle(GREEN_CONFIRMED, forced=True, green=green(4))
        self.assertIsNone(self.raw()['pending'])

    def test_a_forced_red_with_no_ledger_leaves_nothing_forced_beyond_what_absent_already_forces(self):
        led = self.ledger()
        led.settle(RED, forced=True, job_id=J(1))
        self.assertEqual(self.ledger().data, None)  # nothing to record: absent already forces

    def test_a_non_forced_job_changes_the_ledger_only_on_a_confirmed_green(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        before = (self.state / 'ledger' / 'demo.json').read_bytes()
        for outcome in (GREEN_UNCONFIRMED, RED, UNKNOWN):
            led.settle(outcome, forced=False)
            self.assertEqual((self.state / 'ledger' / 'demo.json').read_bytes(), before, outcome)
        led.settle(GREEN_CONFIRMED, forced=False, green=green(2))
        self.assertEqual(self.raw()['green']['job_id'], J(2))

    def test_a_non_forced_green_never_clears_the_markers(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        led.distrust('x')
        led.begin(J(3), H(3), True)
        led.settle(GREEN_CONFIRMED, forced=False, green=green(2))
        d = self.raw()
        self.assertEqual((d['pending']['job_id'], d['distrusted']['reason']), (J(3), 'x'))

    def test_the_same_job_settled_twice_is_one_history_entry(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        led.settle(GREEN_CONFIRMED, forced=False, green=green(1))
        self.assertEqual([g['job_id'] for g in self.raw()['history']], [J(1)])

    def test_a_non_forced_green_with_no_ledger_writes_nothing(self):
        self.ledger().settle(GREEN_CONFIRMED, forced=False, green=green(1))
        self.assertFalse((self.state / 'ledger').exists())

    def test_history_is_newest_first_capped_and_deduplicated(self):
        led = self.ledger()
        for n in range(1, 26):
            led.settle(GREEN_CONFIRMED, forced=False if n > 1 else True, green=green(n))
        d = self.raw()
        self.assertEqual([g['job_id'] for g in d['history']], [J(n) for n in range(25, 5, -1)])
        self.assertEqual(d['green'], d['history'][0])
        led.settle(GREEN_CONFIRMED, forced=False, green=green(25))
        self.assertEqual(len(self.raw()['history']), 20)

    def test_history_is_trimmed_to_the_byte_budget_so_a_settlement_never_fails_for_size(self):
        counts = {('@scope+package-with-a-rather-long-name-%03d#test:db' % i).ljust(194, 'x') + '.json': 1 for i in range(64)}
        self.assertTrue(all(len(name) > 190 for name in counts))
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1, counts=counts))
        for n in range(2, 9):
            led.begin(J(n), H(n), True)
            led.settle(GREEN_CONFIRMED, forced=True, green=green(n, counts=counts))  # the review's repro raised on the 4th
            raw = (self.state / 'ledger' / 'demo.json').read_bytes()
            self.assertLessEqual(len(raw), ledger.MAX_BYTES)
            data = self.raw()
            self.assertEqual((data['green']['job_id'], data['pending']), (J(n), None))
            self.assertEqual(data['history'][0], data['green'])  # the newest is always kept
        history = self.raw()['history']
        self.assertGreaterEqual(len(history), 2)
        self.assertLess(len(history), 8)  # the oldest were dropped, not the newest
        self.assertEqual([g['job_id'] for g in history], [J(n) for n in range(8, 8 - len(history), -1)])
        self.assertIsNotNone(self.ledger().data)  # and a fresh read accepts it

    def test_a_single_green_that_cannot_fit_is_still_an_error_and_keeps_the_marker(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        with patch.object(ledger, 'MAX_BYTES', 200), self.assertRaises(LedgerError):
            led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        self.assertEqual(self.raw()['pending']['job_id'], J(1))

    def test_a_green_that_fits_only_without_its_copy_in_the_history_is_still_refused(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        size = len((self.state / 'ledger' / 'demo.json').read_bytes())
        led.begin(J(2), H(2), True)
        with patch.object(ledger, 'MAX_BYTES', size - 40), self.assertRaises(LedgerError):  # one green is ~600 bytes
            led.settle(GREEN_CONFIRMED, forced=True, green=green(2))
        self.assertEqual(self.raw()['pending']['job_id'], J(2))  # the newest green is never traded away for a write

    def test_trimming_never_touches_the_in_memory_history_of_a_failed_write(self):
        led = self.ledger()
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        led.settle(GREEN_CONFIRMED, forced=False, green=green(2))
        before = copy.deepcopy(led.data)
        with patch.object(ledger.os, 'rename', side_effect=OSError('x')), self.assertRaises(LedgerError):
            led.settle(GREEN_CONFIRMED, forced=False, green=green(3))
        self.assertEqual(led.data, before)

    def test_distrust_is_bounded_and_printable_and_creates_a_ledger(self):
        led = self.ledger()
        led.distrust('red-cold vs green-cached\n' + 'x' * 500)
        d = self.raw()['distrusted']
        self.assertEqual(len(d['reason']), 200)
        self.assertNotIn('\n', d['reason'])
        self.assertIsNone(self.ledger().data['green'])

    def test_latest_same_tree_is_the_newest_green_on_that_tree(self):
        led = self.ledger()
        self.assertIsNone(led.latest_same_tree(H(1001)))
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1, tree=H(77), cache='used'))
        led.settle(GREEN_CONFIRMED, forced=False, green=green(2, tree=H(88)))
        led.settle(GREEN_CONFIRMED, forced=False, green=green(3, tree=H(77), cache='forced'))
        self.assertEqual(led.latest_same_tree(H(77))['job_id'], J(3))
        self.assertEqual(led.latest_same_tree(H(88))['job_id'], J(2))
        self.assertIsNone(led.latest_same_tree(H(99)))

    def test_wipe_removes_the_ledger_and_is_safe_when_there_is_none(self):
        led = self.ledger()
        self.assertFalse(led.wipe())
        led.begin(J(1), H(1), True)
        self.assertTrue(led.wipe())
        self.assertIsNone(self.ledger().data)
        self.assertEqual(led.note, 'no ledger')
        led.begin(J(2), H(2), True)
        with patch.object(ledger.os, 'unlink', side_effect=PermissionError('x')), self.assertRaises(LedgerError):
            led.wipe()

    def test_nothing_in_the_ledger_leaves_the_state_directory(self):
        led = self.ledger()
        led.begin(J(1), H(1), True)
        led.settle(GREEN_CONFIRMED, forced=True, green=green(1))
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ['ledger'])
        self.assertEqual(sorted(p.name for p in (self.state / 'ledger').iterdir()), ['demo.json'])


class NoStaleEntryIsEverCarried(unittest.TestCase):
    """A model of the store and of the controller. A commit has a value `x` for one forced-path input that no task hash
    declares, and a source version per task that every task hash does declare. An entry is keyed by (task, source version),
    so one task can have several entries, and remembers the `x` it was executed with. Random histories of jobs (forced and
    not, green or red, with a promote that lands, half lands, lands without the controller hearing or never starts, a
    controller killed mid-job, reverts of a task's source alone, evictions, wipes, nightly distrust) must never let a job that
    was not forced replay an entry executed with a different `x`.

    A forced job re-executes everything, and the guest's writer replaces the whole store with what it emits
    (cache_promote.Writer.purge); without that, a revert of a task's source would hit an entry from before a forced-path
    change that no forced-path check can see (this model fails when the purge is left out)."""

    TASKS = ['t1', 't2', 't3', 't4']

    def setUp(self):  # the model is about decisions, not durability (AtomicWrites covers that): skip the disk syncs
        patcher = patch.object(ledger.os, 'fsync', lambda fd: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_history(self, seed, purge=True, bounds=None):
        """BOUNDS is None, or (max_unforced_age_hours, max_unforced_greens), either of which may be None: then the model
        keeps a clock, hands it to `decide`, and asserts the bound in its own terms (see `assert_bounded`)."""
        rng = random.Random(seed)
        age_hours, max_greens = bounds or (None, None)
        clock, last_forced_at, greens_since, bound_forced = 1_800_000_000, None, 0, 0
        age_forced = count_forced = 0
        with tempfile.TemporaryDirectory(prefix='ledger-model-') as scratch:
            state = Path(scratch) / 'desktop-ci'
            state.mkdir()
            store, serial = {}, 0
            commits = {}  # commit -> (x, {task: source version})
            probe = type('Probe', (), {
                'has_commit': lambda self, c: c in commits,
                'changed': lambda self, base, c: commits[base][0] != commits[c][0]})()
            born = {}  # entry -> when it was installed
            carried_total = multi_hash = 0
            for step in range(70):
                led = Ledger('demo', IDENTITY, state)
                if bounds:
                    clock += rng.choice([0, 0, 60, 1800, 3600, 3 * 3600, 11 * 3600])
                action = rng.random()
                if action < 0.05:
                    store.clear()  # a wipe empties the store and deletes the ledger first
                    led.wipe()
                    last_forced_at, greens_since = None, 0
                    continue
                if action < 0.12 and store:
                    evicted = rng.choice(sorted(store))  # eviction removes entries only
                    store.pop(evicted)
                    born.pop(evicted)
                    continue
                if action < 0.16:
                    led.distrust('a nightly disagreed')
                    continue
                serial += 1
                commit = f'{serial:040x}'
                old = list(commits.values())
                x, src = (rng.choice(old) if old else (0, {t: 0 for t in self.TASKS}))
                x, src = (rng.choice([0, 1, 2]) if rng.random() < 0.35 else x), dict(src)
                for task in self.TASKS:
                    if rng.random() < 0.25:
                        src[task] = rng.choice([0, 1, 2])
                if old and rng.random() < 0.3:  # a revert of the source alone: the forced-path input stays as it is
                    src = dict(rng.choice(old)[1])
                commits[commit] = (x, src)
                job = f'{serial:032x}'
                requested = rng.random() < 0.1
                if bounds:
                    decision = led.decide(probe, commit, requested=requested, at=clock,
                                          max_unforced_age_hours=age_hours, max_unforced_greens=max_greens)
                else:
                    decision = led.decide(probe, commit, requested=requested)
                forced = decision.forced
                reason = decision.reason or ''
                age_forced += forced and 'older than' in reason
                count_forced += forced and 'greens followed' in reason
                bound_forced += forced and any(part in (decision.reason or '') for part in
                                               ('forced green is older', 'greens followed', 'no forced green in'))
                if not forced and bounds:  # the bound, stated without the ledger: the model knows when it last went cold
                    if age_hours is not None:
                        self.assertIsNotNone(last_forced_at, f'seed {seed} step {step}: carried with no forced green behind it')
                        self.assertLessEqual(clock - last_forced_at, age_hours * 3600,
                                             f'seed {seed} step {step}: carried {clock - last_forced_at} s after the last forced green')
                    if max_greens is not None:
                        self.assertIsNotNone(last_forced_at, f'seed {seed} step {step}: carried with no forced green behind it')
                        self.assertLess(greens_since, max_greens,
                                        f'seed {seed} step {step}: {greens_since} unforced greens in a row, limit {max_greens}')
                if forced:
                    try:
                        led.begin(job, commit, True)
                    except LedgerError:
                        continue
                kill_before_settle = rng.random() < 0.08
                red = rng.random() < 0.2
                executed = {}
                for task in self.TASKS:
                    key = (task, src[task])
                    if not forced and key in store:
                        carried_total += 1
                        if age_hours is not None:  # no entry the store carries is older than the bound
                            self.assertLessEqual(clock - born[key], age_hours * 3600, f'seed {seed} step {step}: {key} is too old')
                        self.assertEqual(store[key], x,
                                         f'seed {seed} step {step}: a job not forced replayed {key} made with x={store[key]} at x={x}')
                    else:
                        executed[key] = x
                multi_hash += len({key[0] for key in store}) < len(store)
                if red:
                    outcome = RED if rng.random() < 0.8 else UNKNOWN
                else:
                    landing = rng.random()
                    installed = dict(executed)
                    if landing < 0.12:  # the promote dies half way: some entries land
                        installed = {k: v for k, v in installed.items() if rng.random() < 0.5}
                        outcome = rng.choice([GREEN_UNCONFIRMED, UNKNOWN])
                    elif landing < 0.2:  # the promote never starts: nothing lands, and nothing is purged
                        installed, outcome = None, rng.choice([GREEN_UNCONFIRMED, UNKNOWN])
                    elif landing < 0.28:  # everything landed but the controller never heard
                        outcome = rng.choice([GREEN_UNCONFIRMED, UNKNOWN])
                    else:
                        outcome = GREEN_CONFIRMED
                    if installed is not None:
                        if forced and purge:
                            store.clear()
                            born.clear()
                        store.update(installed)
                        born.update({k: clock for k in installed})
                if kill_before_settle:
                    continue
                led.settle(outcome, forced=forced, job_id=job, green=green(serial, cache='forced' if forced else 'used', finished_at=stamp(clock)) | {
                    'commit': commit} if outcome == GREEN_CONFIRMED else None)
                if outcome == GREEN_CONFIRMED:
                    last_forced_at, greens_since = (clock, 0) if forced else (last_forced_at, greens_since + 1)
            return carried_total, multi_hash, bound_forced, age_forced, count_forced

    def test_random_histories(self):
        results = [self.run_history(seed) for seed in range(80)]
        self.assertGreater(sum(r[0] for r in results), 100)  # the histories do exercise carrying, not just forcing
        self.assertGreater(sum(r[1] for r in results), 20)  # and a task often has several entries in the store

    BOUNDS = [(24, 20), (3, None), (None, 4), (1, 2), (30, 1), (6, 6), (None, 2), (12, None)]  # (max_unforced_age_hours, max_unforced_greens)

    def test_random_histories_never_run_unforced_past_the_bound(self):
        """The same histories with a clock and the profile's two bounds: no job is carried more than `max_unforced_greens`
        unforced greens after the newest forced green, or more than `max_unforced_age_hours` after it, and no entry the
        store carries is older than the age bound; the old invariant (nothing stale is carried) holds as well."""
        results = {i: [] for i in range(len(self.BOUNDS))}
        for seed in range(160):
            results[seed % len(self.BOUNDS)].append(self.run_history(seed, bounds=self.BOUNDS[seed % len(self.BOUNDS)]))
        everything = [r for rs in results.values() for r in rs]
        self.assertGreater(sum(r[0] for r in everything), 100)  # carrying still happens
        self.assertGreater(sum(r[2] for r in everything), 30)  # and the bound is what forces a good many jobs
        # Each bound is exercised on its own, so histories with the other one switched off cannot carry the assertion.
        # Greens are stamped with the model clock, so a fresh forced green is young and the age bound is a real limit.
        with_age = [r for i, rs in results.items() if self.BOUNDS[i][0] is not None for r in rs]
        count_only = [r for i, rs in results.items() if self.BOUNDS[i][0] is None for r in rs]
        self.assertGreater(len(with_age), 50)
        self.assertGreater(len(count_only), 10)
        self.assertGreater(sum(r[0] for r in with_age), 100)  # histories with an age bound carry entries
        self.assertGreater(sum(r[3] for r in with_age), 20)  # and the age bound is what forces some jobs ('older than')
        self.assertGreater(sum(r[0] for r in count_only), 50)  # count-only histories carry
        self.assertGreater(sum(r[4] for r in count_only), 5)  # and the count bound forces some ('greens followed')
        self.assertEqual(sum(r[3] for r in count_only), 0)  # while a count-only history never forces for age

    def test_the_model_catches_a_missing_bound(self):
        with patch.object(Ledger, '_unforced_bound', staticmethod(lambda *a, **k: None)):
            with self.assertRaises(AssertionError):
                for seed in range(160):
                    self.run_history(seed, bounds=self.BOUNDS[seed % len(self.BOUNDS)])

    def test_the_model_catches_a_bound_that_is_one_too_loose(self):
        real = Ledger._unforced_bound

        def loose(history, age_hours, max_greens, at):
            return real(history, None if age_hours is None else age_hours + 1, None if max_greens is None else max_greens + 1, at)
        with patch.object(Ledger, '_unforced_bound', staticmethod(loose)):
            with self.assertRaises(AssertionError):
                for seed in range(160):
                    self.run_history(seed, bounds=self.BOUNDS[seed % len(self.BOUNDS)])

    def test_the_model_catches_the_naive_rule(self):
        """Without the pending marker (a forced job that dies leaves the ledger on its old base) the invariant breaks."""
        with patch.object(Ledger, 'begin', lambda self, *a, **k: None):
            with self.assertRaises(AssertionError):
                for seed in range(150):
                    self.run_history(seed)

    def test_the_model_catches_a_store_that_keeps_the_older_generation(self):
        """The repro of the review: A runs H0 at X=0; B changes X and the task source (forced) and gets H1; C reverts only
        the source and wants H0 again. If a forced promote only adds its own entries, C replays H0 made at X=0."""
        with self.assertRaises(AssertionError):
            for seed in range(150):
                self.run_history(seed, purge=False)


if __name__ == '__main__':
    unittest.main()
