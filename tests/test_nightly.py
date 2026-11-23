"""`desktop-ci nightly` (desktop_ci/nightly.py): when it may run, what it compares, and what it does about a disagreement."""
from __future__ import annotations

import contextlib
import copy
import fcntl
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from desktop_ci import cachejob, nightly, remote
from desktop_ci import ledger as ledger_mod
from desktop_ci.cachejob import JobReport
from tests import golden_harness as harness
from tests.test_receipt_v4_verify import cache_world, carried_entry

J = lambda n: f'{n:032x}'
INSIDE = datetime(2026, 11, 18, 2, 0, 0)  # a Wednesday, 02:00 local
WINDOW = '01:00-05:00'


def earlier_green(commit, tree, *, cache='used', counts=None, n=7):
    counts = counts if counts is not None else cache_world().base['metrics']['report_counts']
    return ledger_mod.green_record(commit=commit, tree=tree, job_id=J(n), cache=cache, tests_passed=sum(counts.values()),
                                   report_counts=counts, finished_at='2026-11-17T01:00:00Z')


class Compare(unittest.TestCase):
    COUNTS = {'a.json': 5, 'b.json': 3}

    def earlier(self, cache='used', counts=None):
        return {'job_id': J(9), 'cache': cache, 'report_counts': counts or self.COUNTS}

    def test_the_whole_table(self):
        cases = [
            (True, self.COUNTS, None, ('agrees', 0)),
            (True, self.COUNTS, self.earlier('forced'), ('agrees', 0)),
            (True, {}, self.earlier('forced', {'a.json': 99}), ('agrees', 0)),  # a cold green is not compared with a cold green
            (True, {}, self.earlier('unavailable', {'a.json': 99}), ('agrees', 0)),
            (True, self.COUNTS, self.earlier('used'), ('agrees', 0)),
            (True, {'a.json': 6, 'b.json': 3, 'c.json': 9}, self.earlier('used'), ('agrees', 0)),  # more tests cold is expected
            (True, {'a.json': 4, 'b.json': 3}, self.earlier('used'), ('count_drift', 4)),
            (True, {'a.json': 5}, self.earlier('used'), ('count_drift', 4)),  # a report the cold run lacks
            (True, {'a.json': 5, 'b.json': 0}, self.earlier('used'), ('count_drift', 4)),
            (False, {}, None, ('red', 1)),
            (False, {}, self.earlier('forced'), ('red_flaky', 1)),
            (False, {}, self.earlier('unavailable'), ('red_flaky', 1)),
            (False, {}, self.earlier('used'), ('disagreement', 4)),
        ]
        for cold_green, counts, earlier, expected in cases:
            with self.subTest(cold_green=cold_green, earlier=earlier and earlier['cache'], counts=counts):
                outcome, code, reason = nightly.compare(cold_green, counts, earlier)
                self.assertEqual((outcome, code), expected)
                self.assertTrue(reason)

    def test_the_reason_names_the_earlier_job_and_the_first_short_report(self):
        _, _, reason = nightly.compare(True, {'a.json': 1, 'b.json': 3}, self.earlier('used'))
        self.assertIn(J(9)[:8], reason)
        self.assertIn('a.json', reason)
        self.assertIn(J(9)[:8], nightly.compare(False, {}, self.earlier('used'))[2])


class Window(unittest.TestCase):
    def test_between_is_strict(self):
        self.assertEqual(nightly.parse_between('01:00-05:30'), (60, 330))
        self.assertEqual(nightly.parse_between('22:00-02:00'), (1320, 120))
        for bad in ('', '1:00-05:00', '01:00-5:00', '24:00-02:00', '01:60-02:00', '01:00', '01:00-01:00', '01:00-05:00 ', 'a'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                nightly.parse_between(bad)

    def test_seconds_left(self):
        win = nightly.parse_between('01:00-05:00')
        at = lambda h, m, s=0: datetime(2026, 11, 18, h, m, s)
        self.assertEqual(nightly.window_seconds_left(at(1, 0), win), 4 * 3600)
        self.assertEqual(nightly.window_seconds_left(at(4, 59, 30), win), 30)
        self.assertEqual(nightly.window_seconds_left(at(5, 0), win), 0)
        self.assertEqual(nightly.window_seconds_left(at(0, 59, 59), win), 0)
        self.assertEqual(nightly.window_seconds_left(at(12, 0), win), 0)

    def test_a_window_that_crosses_midnight(self):
        win = nightly.parse_between('22:00-02:00')
        at = lambda h, m: datetime(2026, 11, 18, h, m)
        self.assertEqual(nightly.window_seconds_left(at(23, 0), win), 3 * 3600)
        self.assertEqual(nightly.window_seconds_left(at(1, 0), win), 3600)
        self.assertEqual(nightly.window_seconds_left(at(22, 0), win), 4 * 3600)
        self.assertEqual(nightly.window_seconds_left(at(2, 0), win), 0)
        self.assertEqual(nightly.window_seconds_left(at(21, 59), win), 0)
        self.assertEqual(nightly.window_seconds_left(at(12, 0), win), 0)


class Holds(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='nightly-hold-')
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name) / 'hold.d'

    def test_a_fresh_regular_file_holds_and_a_stale_one_does_not(self):
        self.assertEqual(nightly.hold_files(self.dir, 1000.0, 8), [])  # no directory
        self.dir.mkdir()
        (self.dir / 'argus').write_text('')
        os.utime(self.dir / 'argus', (500, 500))
        (self.dir / 'old').write_text('')
        os.utime(self.dir / 'old', (500 - 9 * 3600, 500 - 9 * 3600))
        self.assertEqual(nightly.hold_files(self.dir, 1000.0, 8), ['argus'])
        self.assertEqual(nightly.hold_files(self.dir, 500 + 8 * 3600 + 1, 8), [])  # it expires by itself
        self.assertEqual(nightly.hold_files(self.dir, 500 + 8 * 3600 - 1, 8), ['argus'])

    def test_a_directory_a_symlink_and_a_broken_link_do_not_hold(self):
        self.dir.mkdir()
        (self.dir / 'sub').mkdir()
        outside = self.dir.parent / 'outside'
        outside.write_text('')
        (self.dir / 'link').symlink_to(outside)
        (self.dir / 'dangling').symlink_to(self.dir.parent / 'nowhere')
        now = outside.stat().st_mtime
        self.assertEqual(nightly.hold_files(self.dir, now + 1, 8), [])

    def test_the_hold_directory_may_be_a_file_or_missing(self):
        self.dir.parent.mkdir(exist_ok=True)
        self.dir.write_text('x')
        self.assertEqual(nightly.hold_files(self.dir, 1000.0, 8), [])


class LockProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='nightly-lock-')
        self.addCleanup(temp.cleanup)
        self.paths = [Path(temp.name) / 'a' / 'desktop.lock', Path(temp.name) / 'b.lock', Path(temp.name) / 'c.lock']
        self.holders = []

    def hold(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, 'a')
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.holders.append(handle)
        self.addCleanup(handle.close)

    def free(self, path):
        with open(path, 'a') as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False

    def test_all_free_are_taken_in_order_and_released_together(self):
        locks = nightly.Locks(self.paths)
        self.assertIsNone(locks.try_all())
        self.assertEqual([self.free(p) for p in self.paths], [False, False, False])
        locks.release()
        self.assertEqual([self.free(p) for p in self.paths], [True, True, True])

    def test_one_busy_lock_means_none_stay_held_and_it_is_named_without_blocking(self):
        self.hold(self.paths[2])
        locks = nightly.Locks(self.paths)
        self.assertEqual(locks.try_all(), str(self.paths[2]))  # returned at once: LOCK_NB
        self.assertEqual([self.free(p) for p in self.paths[:2]], [True, True])  # the two it had taken were let go
        self.hold(self.paths[0])
        self.assertEqual(nightly.Locks(self.paths).try_all(), str(self.paths[0]))  # the first busy one in order

    def test_waiting_polls_until_the_deadline_and_then_defers(self):
        self.hold(self.paths[1])
        now, sleeps = [100.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        with self.assertRaises(nightly.Deferred) as raised:
            nightly.take_locks(nightly.Locks(self.paths), 12, sleep, lambda: now[0])
        self.assertIn('b.lock', str(raised.exception))
        self.assertEqual(sum(sleeps), 12)
        self.assertTrue(all(s <= 5 for s in sleeps))
        with self.assertRaises(nightly.Deferred):
            nightly.take_locks(nightly.Locks(self.paths), 0, sleep, lambda: now[0])  # no wait: no sleep
        self.assertEqual(sum(sleeps), 12)

    def test_a_lock_freed_during_the_wait_is_taken(self):
        self.hold(self.paths[1])
        state = {'calls': 0}

        def sleep(seconds):
            state['calls'] += 1
            self.holders[0].close()  # the other job ends

        locks = nightly.Locks(self.paths)
        nightly.take_locks(locks, 30, sleep, lambda: 0.0 + state['calls'])
        self.assertEqual(len(locks.held), 3)
        locks.release()


class Repo(unittest.TestCase):
    """A real repository with the cache-enabled MindHive-shaped config at the tip of `develop`, and a world to match."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='nightly-main-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state' / 'desktop-ci'
        self.state.mkdir(parents=True)
        self.repo = self.root / 'repo'
        harness.git(self.root, 'init', '--quiet', '--initial-branch=develop', str(self.repo))
        self.world = cache_world()
        (self.repo / '.desktop-ci.toml').write_text(self.world.config_text)
        (self.repo / 'a.txt').write_text('a')
        harness.git(self.repo, 'add', '-A')
        harness.git(self.repo, 'commit', '--quiet', '-m', 'tip')
        self.commit = harness.git(self.repo, 'rev-parse', 'HEAD')
        self.tree = harness.git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.required = self.root / 'required.json'
        self.required.write_bytes(self.world.profile_raw)
        self.result = self.root / 'result.json'
        env = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state'), 'DESKTOP_CI_LOCKS': '',
                                      'BATCH_GATE_DESKTOP_LOCK': ''})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (('user_config', lambda: {}), ('settings', lambda: {'host': 'h'}),
                            ('load_guest_files', lambda: {}), ('profile_for', lambda files, config: ('p' * 64, {}))):
            patcher = patch.object(remote, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []

    # a receipt for the tip, as the guest would have made it
    def receipt(self, *, red=False, carry=0, change=None):
        value = copy.deepcopy(self.world.base)
        value.update(commit=self.commit, tree=self.tree, schema=4, cache='forced', carried={})
        if red:
            names = [s['name'] for s in value['steps']]
            value['exit_code'] = 1
            value['steps'] = value['steps'][:names.index('application-checks') + 1]
            value['steps'][-1]['exit_code'] = 1
        if change:
            change(value)
        return value

    def runner(self, value, *, exit_code=None, promote=True, valid=True, probe_locks=True):
        def run(job, run_job, context, **kwargs):
            self.calls.append((job, context))
            if probe_locks:
                self.assert_locks_held()
            if valid:
                Path(job.result).write_text(json.dumps(value, sort_keys=True) + '\n')
            code = exit_code if exit_code is not None else (1 if value['exit_code'] else 0)
            return JobReport(code, J(50), True, 'requested', value if valid else None, promote, 'x')
        return run

    def assert_locks_held(self):
        for path in remote.lock_paths([]):
            with open(path, 'a') as probe:
                with self.assertRaises(OSError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def main(self, *extra, run=None, now=INSIDE, clock=lambda: 1000.0, between=WINDOW, branch='develop', repo=None, require=None):
        argv = ['--repo', str(repo or self.repo), '--branch', branch, '--project', 'mindhive',
                '--require', str(require or self.required), '--between', between, *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = nightly.main(argv, run=run, now_fn=lambda: now, sleep=lambda s: None, clock=clock)
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def records(self):
        path = self.state / 'nightly' / 'mindhive.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def ledger(self):
        return cachejob.ledger_for(project_config_of(self.world), 'mindhive')


def project_config_of(world):
    return world.config


class Runs(Repo):
    def test_a_green_cold_job_with_nothing_to_compare_agrees(self):
        code, out, err = self.main(run=self.runner(self.receipt()))
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual((summary['outcome'], summary['exit'], summary['commit'], summary['tree'], summary['project'],
                          summary['branch'], summary['job_id']), ('agrees', 0, self.commit, self.tree, 'mindhive', 'develop', J(50)))
        self.assertEqual(self.records(), [summary])
        record = self.state / 'nightly'
        self.assertEqual((oct(record.stat().st_mode & 0o777), oct((record / 'mindhive.jsonl').stat().st_mode & 0o777)),
                         ('0o700', '0o600'))
        self.assertIsNone(self.ledger().data and self.ledger().data['distrusted'])

    def test_what_the_runner_is_asked_to_do(self):
        self.main(run=self.runner(self.receipt()))
        (job, context), = self.calls
        self.assertEqual((job.operation, job.force, job.nightly, job.no_cache, job.commit, job.project, job.task, job.config, job.require),
                         ('checks', True, True, False, self.commit, 'mindhive', None, None, str(self.required)))
        conf, repo, commit, config, raw, files, profile, hashes, seconds, bound, required, required_sha = context
        self.assertEqual((commit, bound, repo, 'cache' in config, required_sha), (self.commit, 'mindhive', self.repo.resolve(), True,
                                                                              harness.sha256(self.world.profile_raw)))
        self.assertEqual(required['phases'], ['lint', 'typecheck', 'test'])

    def test_the_result_goes_to_a_private_temporary_file_unless_a_path_is_given(self):
        self.main(run=self.runner(self.receipt()))
        (job, _), = self.calls
        self.assertFalse(Path(job.result).exists())  # removed with its directory
        self.assertNotEqual(job.result, str(self.result))
        self.calls.clear()
        self.main('--result', str(self.result), run=self.runner(self.receipt()))
        self.assertEqual(self.calls[0][0].result, str(self.result))
        self.assertTrue(self.result.exists())

    def test_the_tip_is_the_branch_as_the_repo_has_it_and_origin_is_the_fallback(self):
        harness.git(self.repo, 'checkout', '--quiet', '-b', 'other')
        (self.repo / 'a.txt').write_text('b')
        harness.git(self.repo, 'commit', '--quiet', '-am', 'other')
        self.assertEqual(nightly.tip_of(self.repo, 'develop'), self.commit)
        self.assertEqual(nightly.tip_of(self.repo, 'other'), harness.git(self.repo, 'rev-parse', 'HEAD'))
        harness.git(self.repo, 'update-ref', 'refs/remotes/origin/remote-only', self.commit)
        self.assertEqual(nightly.tip_of(self.repo, 'remote-only'), self.commit)
        self.assertIsNone(nightly.tip_of(self.repo, 'nothing'))

    def test_a_green_job_that_the_cache_agrees_with(self):
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree))
        code, out, _ = self.main(run=self.runner(self.receipt()))
        self.assertEqual((code, json.loads(out)['compared_job'], json.loads(out)['compared_cache']), (0, J(7), 'used'))

    def test_count_drift_exits_4_and_distrusts_the_ledger(self):
        counts = {k: v + 1 for k, v in self.world.base['metrics']['report_counts'].items()}  # the cache claimed one more each
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree, counts=counts))
        code, out, _ = self.main(run=self.runner(self.receipt()))
        self.assertEqual((code, json.loads(out)['outcome']), (4, 'count_drift'))
        data = self.ledger().data
        self.assertIn('nightly count_drift', data['distrusted']['reason'])
        probe = ledger_mod.GitProbe(self.repo, [])
        self.assertEqual(self.ledger().decide(probe, self.commit).reason[:11], 'distrusted:')  # the next gate job is forced

    def test_green_cached_against_red_cold_is_a_disagreement_that_distrusts(self):
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree))
        code, out, _ = self.main(run=self.runner(self.receipt(red=True)))
        self.assertEqual((code, json.loads(out)['outcome']), (4, 'disagreement'))
        self.assertIsNotNone(self.ledger().data['distrusted'])

    def test_red_against_nothing_or_a_cold_green_is_an_ordinary_red_and_distrusts_nothing(self):
        code, out, _ = self.main(run=self.runner(self.receipt(red=True)))
        self.assertEqual((code, json.loads(out)['outcome']), (1, 'red'))
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree, cache='forced'))
        code, out, _ = self.main(run=self.runner(self.receipt(red=True)))
        self.assertEqual((code, json.loads(out)['outcome']), (1, 'red_flaky'))
        self.assertIsNone(self.ledger().data['distrusted'])

    def test_only_a_green_on_the_same_tree_is_compared(self):
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, 'f' * 40))
        code, out, _ = self.main(run=self.runner(self.receipt(red=True)))
        self.assertEqual((code, json.loads(out)['compared_job']), (1, None))

    def test_the_earlier_green_is_read_before_the_run_not_after(self):
        base = self.runner(self.receipt())

        def run(job, run_job, context, **kwargs):
            led = self.ledger()  # the job's own settle puts a newer green on the same tree at the front of the history
            led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree, cache='forced', n=60))
            return base(job, run_job, context, **kwargs)

        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree, n=7))
        code, out, _ = self.main(run=run)
        self.assertEqual(json.loads(out)['compared_job'], J(7))

    def test_nothing_returned_a_bad_result_or_a_refused_receipt_is_exit_3_and_compares_nothing(self):
        led = self.ledger()
        led.settle(ledger_mod.GREEN_CONFIRMED, forced=True, green=earlier_green(self.commit, self.tree))
        for label, run in (
                ('unavailable', self.runner(self.receipt(), exit_code=3, valid=False)),
                ('no result', self.runner(self.receipt(), valid=False)),
                ('receipt refused', self.runner(self.receipt(change=lambda r: r.update(tree='f' * 40)))),
                ('receipt for another commit', self.runner(self.receipt(change=lambda r: r.update(commit='f' * 40))))):
            with self.subTest(label):
                code, out, _ = self.main(run=run)
                self.assertEqual((code, json.loads(out)['outcome']), (3, 'unavailable'))
                self.assertIsNone(self.ledger().data['distrusted'])  # nothing was compared, so nothing is distrusted
                if label in ('unavailable', 'no result'):  # refused by the runner's report, before verify-receipt is asked
                    self.assertIn('did not return a valid result', json.loads(out)['reason'])
                else:
                    self.assertIn('verify-receipt refused', json.loads(out)['reason'])

    def test_a_runner_that_raises_still_releases_the_locks(self):
        def boom(*args, **kwargs):
            raise RuntimeError('x')

        with self.assertRaises(RuntimeError):
            self.main(run=boom)
        for path in remote.lock_paths([]):
            with open(path, 'a') as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


class Deferrals(Repo):
    def deferred(self, *extra, check_free=True, **kw):
        record = self.state / 'nightly' / 'mindhive.jsonl'
        if record.exists():
            record.unlink()
        runner = self.runner(self.receipt())
        code, out, _ = self.main(*extra, run=runner, **kw)
        self.assertEqual(code, 75)
        self.assertEqual(self.calls, [])  # nothing ran
        row = json.loads(out)
        self.assertEqual((row['outcome'], row['exit']), ('deferred', 75))
        self.assertEqual(self.records(), [row])
        if check_free:
            for path in remote.lock_paths([]):  # and nothing stays locked
                with open(path, 'a') as probe:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return row['reason']

    def test_outside_the_window(self):
        for hour in (0, 5, 12, 23):
            with self.subTest(hour=hour):
                self.assertIn('outside', self.deferred(now=datetime(2026, 11, 18, hour, 30)))

    def test_a_window_too_short_for_the_job(self):
        seconds = self.world.config['limits']['job_seconds']
        minutes = seconds // 60
        reason = self.deferred(between='01:00-02:10', now=datetime(2026, 11, 18, 2, 0))
        self.assertIn('the job needs', reason)
        self.assertEqual(self.main(run=self.runner(self.receipt()), between='01:00-%02d:%02d' % divmod(120 + minutes + 20, 60))[0], 0)

    def test_a_fresh_hold_file_defers_and_a_stale_one_does_not(self):
        hold = self.state / 'hold.d'
        hold.mkdir()
        (hold / 'argus').write_text('')
        os.utime(hold / 'argus', (1000, 1000))
        self.assertIn('hold file: argus', self.deferred())
        os.utime(hold / 'argus', (1000 - 9 * 3600, 1000 - 9 * 3600))
        self.assertEqual(self.main(run=self.runner(self.receipt()))[0], 0)

    def test_a_hold_directory_and_age_can_be_chosen(self):
        other = self.root / 'mine'
        other.mkdir()
        (other / 'x').write_text('')
        os.utime(other / 'x', (1000 - 2 * 3600, 1000 - 2 * 3600))
        self.assertIn('hold file: x', self.deferred('--hold-dir', str(other)))
        self.assertEqual(self.main('--hold-dir', str(other), '--hold-max-age-hours', '1', run=self.runner(self.receipt()))[0], 0)

    def test_a_busy_lock_defers_at_once_for_every_lock_a_run_would_take(self):
        extra = self.root / 'overseer.lock'
        for name, args, env in (('machine', [], {}), ('flag', ['--lock', str(extra)], {}),
                                ('env', [], {'DESKTOP_CI_LOCKS': str(extra)}), ('gate env', [], {'BATCH_GATE_DESKTOP_LOCK': str(extra)})):
            with self.subTest(name=name), patch.dict(os.environ, env):
                paths = remote.lock_paths([str(extra)] if name == 'flag' else [])
                target = paths[0] if name == 'machine' else extra
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, 'a') as holder:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    reason = self.deferred(*args, check_free=False)
                    others = [p for p in remote.lock_paths([str(extra)] if name == 'flag' else []) if p != target]
                    for path in others:  # every other lock was let go
                        with open(path, 'a') as probe:
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn('a desktop lock is busy', reason)
                self.assertIn(target.name, reason)

    def test_a_hold_file_that_appears_while_the_locks_are_taken_still_defers(self):
        real = nightly.take_locks
        hold = self.state / 'hold.d'

        def take(locks, wait, sleep, clock):
            real(locks, wait, sleep, clock)
            hold.mkdir(exist_ok=True)
            (hold / 'argus').write_text('')
            os.utime(hold / 'argus', (1000, 1000))

        with patch.object(nightly, 'take_locks', take):
            self.assertIn('hold file', self.deferred())

    def test_the_window_closing_while_it_waited_defers_too(self):
        times = iter([INSIDE, datetime(2026, 11, 18, 5, 30)])
        out, err = io.StringIO(), io.StringIO()
        argv = ['--repo', str(self.repo), '--branch', 'develop', '--project', 'mindhive', '--require', str(self.required),
                '--between', WINDOW]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(argv, run=self.runner(self.receipt()), now_fn=lambda: next(times), sleep=lambda s: None,
                                clock=lambda: 1000.0)
        self.assertEqual((code, self.calls), (75, []))

    def test_waiting_for_a_lock_is_bounded_by_wait_seconds_and_succeeds_if_it_frees(self):
        path = remote.lock_paths([])[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = open(path, 'a')
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(holder.close)
        ticks = {'n': 0}

        def clock():
            return 1000.0 + ticks['n']

        def sleep(seconds):
            ticks['n'] += seconds
            if ticks['n'] >= 10:
                holder.close()

        out, err = io.StringIO(), io.StringIO()
        argv = ['--repo', str(self.repo), '--branch', 'develop', '--project', 'mindhive', '--require', str(self.required),
                '--between', WINDOW, '--wait-seconds', '60']
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(argv, run=self.runner(self.receipt()), now_fn=lambda: INSIDE, sleep=sleep, clock=clock)
        self.assertEqual(code, 0)


class LockOrder(Repo):
    def test_the_locks_are_taken_in_the_order_run_takes_them(self):
        extra = self.root / 'overseer.lock'
        order = []
        real_flock = fcntl.flock

        def spy(handle, flags):
            order.append(Path(handle.name))
            return real_flock(handle, flags)

        with patch.dict(os.environ, {'DESKTOP_CI_LOCKS': str(extra)}), patch.object(nightly.fcntl, 'flock', spy):
            self.main('--lock', str(self.root / 'z.lock'), run=self.runner(self.receipt(), probe_locks=False))
            expected = remote.lock_paths([str(self.root / 'z.lock')])
        self.assertEqual(order, expected)
        self.assertEqual(order[0].name, 'desktop.lock')  # desktop-ci's own lock first, then the rest sorted


class Refusals(Repo):
    def refused(self, *extra, **kw):
        code, out, err = self.main(*extra, run=self.runner(self.receipt()), **kw)
        self.assertEqual(code, 2)
        self.assertEqual((self.calls, self.records()), ([], []))
        return err

    def test_a_project_with_no_cache_table(self):
        (self.repo / '.desktop-ci.toml').write_text(harness.fixture_bytes('mindhive.desktop-ci.toml').decode())
        harness.git(self.repo, 'commit', '--quiet', '-am', 'no cache')
        self.assertIn('turned the cache on', self.refused())

    def test_bad_branches_and_windows(self):
        self.assertIn('not a branch in --repo', self.refused(branch='missing'))
        for bad in ('a..b', 'a/', 'x.lock', 'a b', '', '.hidden', 'a'*101):
            with self.subTest(branch=bad):
                self.assertIn('is not a branch name', self.refused(branch=bad))
        for bad in ('', '25:00-02:00', '01:00-01:00'):
            with self.subTest(between=bad):
                self.assertIn('--between', self.refused(between=bad))
        self.assertIn('--wait-seconds', self.refused('--wait-seconds', '7200'))
        self.assertIn('--hold-max-age-hours', self.refused('--hold-max-age-hours', '0'))

    def test_a_missing_between_is_a_usage_error_there_is_no_run_now(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            nightly.main(['--repo', str(self.repo), '--branch', 'develop', '--require', str(self.required)])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn('--between', err.getvalue())

    def test_a_profile_whose_phases_differ_from_the_config(self):
        other = self.root / 'other.json'
        profile = json.loads(self.world.profile_raw)
        profile['phases'] = ['lint', 'test']
        other.write_text(json.dumps(profile))
        self.assertIn('phases differ', self.refused(require=other))

    def test_a_repo_that_is_bound_to_another_project(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            nightly.main(['--repo', str(self.repo), '--branch', 'develop', '--project', 'argus', '--require', str(self.required),
                          '--between', WINDOW], run=self.runner(self.receipt()), now_fn=lambda: INSIDE)
        self.assertEqual(stop.exception.code, 2)
        self.assertIn('says it is project mindhive', err.getvalue())


class Registered(unittest.TestCase):
    def test_nightly_is_a_subcommand_and_its_help_names_the_exits(self):
        with patch.object(nightly, 'main', lambda argv: 17):
            self.assertEqual(remote.main(['nightly', '--x']), 17)
        text = nightly.__doc__
        for word in ('DISAGREE', '75 deferred', '--between', 'hold.d', 'without blocking'):
            self.assertIn(word, text)


class RealLifecycle(unittest.TestCase):
    """The nightly through the real controller (cachejob.run and remote.run_job against a stubbed transport), not a runner
    stub: what the ledger holds when the nightly says what it says."""

    def setUp(self):
        from tests.test_receipt_v4_controller import Drive
        self.drive = Drive(self)
        self.calls = []
        env = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.drive.root / 'state'), 'XDG_CONFIG_HOME': str(self.drive.root / 'config'),
                                      'DESKTOP_CI_LOCKS': '', 'BATCH_GATE_DESKTOP_LOCK': ''})
        env.start()
        self.addCleanup(env.stop)
        transport = patch.object(remote, 'tailscale', self.transport)
        transport.start()
        self.addCleanup(transport.stop)
        self.after_job = None

    def transport(self, *args, **kwargs):
        answer = self.drive.transport(*args, **kwargs)
        self.calls.append(1)
        if self.after_job:
            self.after_job()
        return answer

    def nightly(self, nows, between=WINDOW):
        times = iter(nows)
        argv = ['--repo', str(self.drive.repo), '--branch', 'develop', '--project', 'mindhive',
                '--require', str(self.drive.required), '--between', between]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(argv, now_fn=lambda: next(times), sleep=lambda s: None, clock=lambda: 1000.0)
        return code, json.loads(out.getvalue()) if out.getvalue().strip() else None, err.getvalue()

    def ledger(self):
        return self.drive.ledger_data()

    def test_a_clean_nightly_settles_the_ledger_after_it_verified(self):
        code, row, _ = self.nightly([INSIDE] * 3)
        self.assertEqual((code, row['outcome']), (0, 'agrees'))
        data = self.ledger()
        self.assertEqual((data['green']['job_id'], data['pending'], data['green']['cache']), (row['job_id'], None, 'forced'))

    def test_a_result_verify_receipt_refuses_leaves_the_ledger_unsettled_and_the_marker_in_place(self):
        def tamper():  # the trusted profile changed while the job ran: the receipt no longer echoes its pin
            self.drive.required.write_bytes(self.drive.profile_raw + b' ')

        self.after_job = tamper
        code, row, _ = self.nightly([INSIDE] * 3)
        self.assertEqual((code, row['outcome']), (3, 'unavailable'))
        self.assertIn('verify-receipt refused', row['reason'])
        data = self.ledger()
        self.assertIsNone(data['green'])  # not advanced
        self.assertEqual(data['pending']['job_id'], row['job_id'])  # and the next job is forced
        self.after_job = None
        self.drive.required.write_bytes(self.drive.profile_raw)
        self.assertIn('an earlier forced job did not finish cleanly', self.drive.run().stderr)

    def test_a_refused_verdict_does_not_advance_a_ledger_that_already_has_a_base(self):
        self.drive.run()  # a forced green: the base
        before = self.ledger()['green']
        self.drive.commit({'docs/r.md': 'new tip'})
        self.after_job = lambda: self.drive.required.write_bytes(self.drive.profile_raw + b' ')
        code, row, _ = self.nightly([INSIDE] * 3)
        self.assertEqual(code, 3)
        data = self.ledger()
        self.assertEqual((data['green'], data['pending']['job_id']), (before, row['job_id']))

    def test_a_red_result_that_verifies_clears_the_marker_and_distrusts_nothing_without_a_cached_green(self):
        self.drive.mode = {'red': True}
        code, row, _ = self.nightly([INSIDE] * 3)
        self.assertEqual((code, row['outcome']), (1, 'red'))
        self.assertIsNone(self.ledger()['pending'])

    def test_admission_reserves_the_job_the_transport_slack_the_verify_and_the_export(self):
        seconds = self.drive.config['limits']['job_seconds']
        need = seconds + nightly.RESERVE_AFTER + nightly.EXPORT_ALLOWANCE
        self.assertGreater(nightly.EXPORT_ALLOWANCE, 0)
        self.assertEqual(nightly.RESERVE_AFTER, nightly.TRANSPORT_SLACK + nightly.VERIFY_SLACK)
        self.assertGreaterEqual(nightly.TRANSPORT_SLACK, 90)  # remote.run_job waits for the unit's seconds plus 90
        # a window that closes `need - 1` seconds from now: too short; `need + 1`: enough (the end is on a minute)
        end_short = (2 * 3600 + need - 1) // 60  # the window closes at 02:00 plus (end_short * 60 - 7200) seconds
        end_ok = end_short + 1
        self.assertLess(end_short * 60 - 2 * 3600, need)
        self.assertGreaterEqual(end_ok * 60 - 2 * 3600, need)
        short = self.nightly([INSIDE] * 3, between='01:00-%02d:%02d' % divmod(end_short, 60))
        self.assertEqual((short[0], short[1]['outcome']), (75, 'deferred'))
        self.assertEqual(self.calls, [])  # the tight window never dispatched
        code, row, _ = self.nightly([INSIDE] * 3, between='01:00-%02d:%02d' % divmod(end_ok, 60))
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [1])

    def test_the_admission_before_the_locks_and_the_one_after_each_need_the_full_margin(self):
        seconds = self.drive.config['limits']['job_seconds']
        need = seconds + nightly.RESERVE_AFTER + nightly.EXPORT_ALLOWANCE
        close = datetime(2026, 11, 18, 5, 0, 0)
        tight = close - __import__('datetime').timedelta(seconds=need - 1)
        roomy = close - __import__('datetime').timedelta(seconds=need + 60)
        for first, second, label in ((tight, roomy, 'before the locks'), (roomy, tight, 'after the locks')):
            with self.subTest(label):
                code, row, _ = self.nightly([first, second, roomy])
                self.assertEqual((code, row['outcome']), (75, 'deferred'))
        self.assertEqual(self.calls, [])

    def test_the_window_is_rechecked_immediately_before_dispatch_with_the_unit_and_the_transport_slack(self):
        seconds = self.drive.config['limits']['job_seconds']
        late = datetime(2026, 11, 18, 5, 0, 0) - __import__('datetime').timedelta(seconds=seconds + nightly.RESERVE_AFTER - 1)
        code, row, _ = self.nightly([INSIDE, INSIDE, late])  # the export and the lock wait used up the margin
        self.assertEqual((code, row['outcome']), (75, 'deferred'))
        self.assertIn('the job needs', row['reason'])
        self.assertEqual(self.calls, [])  # nothing was dispatched
        data = self.ledger()
        self.assertEqual((data and data['pending'], data and data['green']), (None, None))  # the marker was withdrawn
        ok = datetime(2026, 11, 18, 5, 0, 0) - __import__('datetime').timedelta(seconds=seconds + nightly.RESERVE_AFTER + 1)
        self.assertEqual(self.nightly([INSIDE, INSIDE, ok])[0], 0)

    def test_a_hold_file_that_appears_before_dispatch_also_stops_the_job(self):
        hold = self.drive.state / 'hold.d'
        original = remote.source.export_snapshot

        def export(*args, **kwargs):
            result = original(*args, **kwargs)
            hold.mkdir(exist_ok=True)
            (hold / 'argus').write_text('')
            os.utime(hold / 'argus', (1000, 1000))
            return result

        with patch.object(remote.source, 'export_snapshot', export):
            code, row, _ = self.nightly([INSIDE] * 3)
        self.assertEqual((code, row['outcome']), (75, 'deferred'))
        self.assertIn('hold file', row['reason'])
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
