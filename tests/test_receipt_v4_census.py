"""Receipt v4, step 3: the census's carry mode.

A Turbo cache hit on a test task writes no Vitest report. In carry mode the census (still run as the project account,
still reading only what the job wrote) says which test tasks were served from the cache and so have no report of the
job's own: `carry: {hits: [{task, hash}]}`. It judges the run reports green but leaves "is every required report
there, at its floor" to the worker, which adds the restored evidence first. A request without `carry` is the old one,
to the byte (tests/test_golden_old_receipts.py pins that)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.golden_harness import build_checkout, summary_task, vitest_report
from tests.helpers import ROOT, load_module

census = load_module('census_carry_under_test', ROOT / 'desktop_ci' / 'guest' / 'census.py')
COMMIT = 'ab' * 20
PROFILE = {'required_reports': {'@x+web#test.json': 3, '@x+db#test:db.json': 2, '++#test:scripts.json': 1},
           'critical_suite_pattern': None}
H1, H2, H3 = '1' * 16, '2' * 16, '3' * 16


def task(task_id, status, hash_, *, source=None, code=0, **extra):
    value = summary_task(task_id, status, code, hash_=hash_)
    if source is None:
        value['cache'].pop('source', None)
    else:
        value['cache']['source'] = source
    value.update(extra)
    return value


class Run:
    """One census run over a throwaway checkout; `reports` maps a report name to a passed count."""

    def __init__(self, reports, tasks=None, *, green=True, profile=None, carry=True, summaries=None, operation='checks'):
        self.scratch = tempfile.TemporaryDirectory(prefix='carry-census-')
        spec = {'reports': {name: vitest_report(name, passed) for name, passed in reports.items()}}
        if tasks is not None:
            spec['summaries'] = summaries or {'3MDdSULHzg5Z0vljMGCQAmdZlDJ.json': {'tasks': tasks}}
        self.repo, self.runs = build_checkout(self.scratch.name, spec, COMMIT, operation)
        self.request = {'repo': str(self.repo), 'commit': COMMIT, 'operation': operation, 'green': green,
                        'profile': profile or PROFILE, 'runs_root': str(self.runs)}
        if carry is not None:
            self.request['carry'] = carry

    def collect(self):
        request = self.request
        return census.collect(request['repo'], request['commit'], request['operation'], request['green'],
                              request['profile'], request['runs_root'], carry=request.get('carry') is True)


class CarryCase(unittest.TestCase):
    def run_census(self, reports, tasks=None, **kwargs):
        run = Run(reports, tasks, **kwargs)
        self.addCleanup(run.scratch.cleanup)
        return run

    def hits(self, reports, tasks, **kwargs):
        metrics, failed, hits = self.run_census(reports, tasks, **kwargs).collect()
        return hits

    def refused(self, reports, tasks, pattern, **kwargs):
        run = self.run_census(reports, tasks, **kwargs)
        with self.assertRaisesRegex(census.CensusError, pattern):
            run.collect()


class WhichTasksAreCarried(CarryCase):
    def test_a_remote_hit_on_a_test_task_with_no_report_of_its_own_is_carried(self):
        reports = {'@x+web#test.json': 3, '++#test:scripts.json': 1}
        tasks = [task('@x/web#test', 'MISS', H1), task('//#test:scripts', 'MISS', H2),
                 task('@x/db#test:db', 'HIT', H3, source='REMOTE')]
        self.assertEqual(self.hits(reports, tasks), [{'task': '@x/db#test:db', 'hash': H3}])

    def test_the_hits_are_sorted_by_task_and_carry_only_the_task_and_its_hash(self):
        tasks = [task('@x/z#test', 'HIT', H1, source='REMOTE'), task('@x/a#test', 'HIT', H2, source='REMOTE')]
        got = self.hits({}, tasks)
        self.assertEqual(got, [{'task': '@x/a#test', 'hash': H2}, {'task': '@x/z#test', 'hash': H1}])

    def test_a_report_the_job_wrote_wins_the_task_is_run_not_carried(self):
        tasks = [task('@x/web#test', 'HIT', H1, source='REMOTE')]
        self.assertEqual(self.hits({'@x+web#test.json': 3}, tasks), [])

    def test_a_task_that_executed_in_this_job_is_never_carried(self):
        tasks = [task('@x/web#test', 'HIT', H1, source='REMOTE'), task('@x/web#test', 'MISS', H1)]
        self.assertEqual(self.hits({}, tasks), [])

    def test_a_local_only_hit_is_not_a_cache_hit_from_the_store(self):
        self.assertEqual(self.hits({}, [task('@x/web#test', 'HIT', H1, source='LOCAL')]), [])
        self.assertEqual(self.hits({}, [task('@x/web#test', 'HIT', H1)]), [])  # no source at all

    def test_a_local_replay_of_a_task_the_store_already_served_is_still_one_remote_hit(self):
        tasks = [task('@x/web#test', 'HIT', H1, source='REMOTE'), task('@x/web#test', 'HIT', H1, source='LOCAL')]
        self.assertEqual(self.hits({}, tasks), [{'task': '@x/web#test', 'hash': H1}])

    def test_only_test_tasks_are_carried(self):
        tasks = [task(t, 'HIT', H1, source='REMOTE') for t in ('@x/web#lint', '@x/web#typecheck', '@x/web#build', '@x/web#testing')]
        self.assertEqual(self.hits({}, tasks), [])

    def test_every_test_task_shape_the_promote_writes_is_recognized(self):
        names = ['@x/web#test', '@x/web#test:db', '@x/web#test:live', '@x/web#test:slow', '@x/web#test-unit', '//#test:scripts',
                 'plain#test']
        got = self.hits({}, [task(n, 'HIT', H1, source='REMOTE') for n in names])
        self.assertEqual(sorted(h['task'] for h in got), sorted(names))

    def test_the_test_task_pattern_is_the_one_the_promote_uses(self):
        promote = (ROOT / 'desktop_ci' / 'guest' / 'cache_promote.py').read_text()
        line = next(l for l in promote.splitlines() if l.startswith('TEST_TASK = '))
        self.assertEqual(line, "TEST_TASK = re.compile(r'" + census.TEST_TASK.pattern + "')")


class WhatIsRefused(CarryCase):
    def test_two_different_hashes_for_one_task_are_ambiguous(self):
        tasks = [task('@x/web#test', 'HIT', H1, source='REMOTE'), task('@x/web#test', 'HIT', H2, source='REMOTE')]
        self.refused({}, tasks, 'inconsistent')

    def test_a_hit_that_shows_a_failure_is_refused(self):
        self.refused({}, [task('@x/web#test', 'HIT', H1, source='REMOTE', code=1)], 'inconsistent')

    def test_an_absent_exit_code_is_fine_and_a_non_integer_one_is_refused(self):
        hit = task('@x/web#test', 'HIT', H1, source='REMOTE')
        del hit['execution']['exitCode']
        self.assertEqual(len(self.hits({}, [hit])), 1)
        bad = task('@x/web#test', 'HIT', H1, source='REMOTE', code='0')
        self.refused({}, [bad], 'inconsistent')

    def test_one_believable_hit_does_not_excuse_another_record_of_the_same_task_that_is_not(self):
        good = task('@x/web#test', 'HIT', H1, source='REMOTE')
        failing = task('@x/web#test', 'HIT', H1, source='REMOTE', code=1)
        self.refused({}, [good, failing], 'inconsistent')
        self.refused({}, [failing, good], 'inconsistent')

    def test_a_hit_with_a_bad_hash_or_task_id_is_refused_not_skipped(self):
        for bad in ('ABCDEF0123456789', 'abc', None, 7, 'z' * 16):
            with self.subTest(hash=bad):
                self.refused({}, [task('@x/web#test', 'HIT', bad, source='REMOTE')], 'inconsistent')

    def test_a_test_task_hit_with_an_unusable_task_id_is_refused_not_skipped(self):
        for bad in ('@x/' + 'a' * 190 + '#test', '@x/we b#test', '@x/web#test\n'):
            with self.subTest(task=bad):
                self.refused({}, [task(bad, 'HIT', H1, source='REMOTE')], 'inconsistent')
        self.assertEqual(self.hits({}, [task('not a task id', 'HIT', H1, source='REMOTE')]), [])  # not a test task at all

    def test_more_than_64_carried_tasks_is_refused(self):
        tasks = [task(f'@x/p{i}#test', 'HIT', f'{i:016x}', source='REMOTE') for i in range(65)]
        self.refused({}, tasks, 'more than 64')
        ok = tasks[:64]
        self.assertEqual(len(self.hits({}, ok)), 64)

    def test_an_unreadable_summary_is_not_evidence_and_no_summary_means_nothing_is_carried(self):
        run = self.run_census({'@x+web#test.json': 3}, [task('@x/db#test:db', 'HIT', H1, source='REMOTE')])
        (run.repo / '.turbo' / 'runs' / 'zzzzzzzzzz.json').write_bytes(b'{bad')
        self.assertEqual(run.collect()[2], [{'task': '@x/db#test:db', 'hash': H1}])
        none = self.run_census({'@x+web#test.json': 3}, None)
        self.assertEqual(none.collect()[2], [])

    def test_a_summary_symlink_or_fifo_cannot_make_a_hit(self):
        run = self.run_census({}, [])
        real = run.repo / 'real.json'
        real.write_text(json.dumps({'tasks': [task('@x/web#test', 'HIT', H1, source='REMOTE')]}))
        (run.repo / '.turbo' / 'runs' / 'linkedrun1.json').symlink_to(real)
        self.assertEqual(run.collect()[2], [])

    def test_hits_are_merged_across_summaries_and_an_execution_in_any_of_them_wins(self):
        two = {'AAAAAAAAAA.json': {'tasks': [task('@x/web#test', 'HIT', H1, source='REMOTE')]},
               'BBBBBBBBBB.json': {'tasks': [task('@x/web#test', 'MISS', H1)]}}
        self.assertEqual(self.hits({}, [], summaries=two), [])
        same = {'AAAAAAAAAA.json': {'tasks': [task('@x/web#test', 'HIT', H1, source='REMOTE')]},
                'BBBBBBBBBB.json': {'tasks': [task('@x/db#test:db', 'HIT', H2, source='REMOTE')]}}
        self.assertEqual(len(self.hits({}, [], summaries=same)), 2)


class TheRunReportsAreStillJudged(CarryCase):
    def test_carry_mode_does_not_judge_required_presence_or_floors_the_worker_does_after_restoring(self):
        metrics, failed, hits = self.run_census({'@x+web#test.json': 3}, [task('@x/db#test:db', 'HIT', H1, source='REMOTE')]).collect()
        self.assertEqual((metrics['tests_passed'], metrics['reports'], metrics['report_counts']), (3, 1, {'@x+web#test.json': 3}))
        self.assertEqual(hits, [{'task': '@x/db#test:db', 'hash': H1}])
        below = self.run_census({'@x+web#test.json': 1}, [])
        self.assertEqual(below.collect()[0]['report_counts'], {'@x+web#test.json': 1})  # below its floor of 3: judged later

    def test_with_nothing_run_and_everything_carried_the_run_metrics_are_empty_not_an_error(self):
        metrics, failed, hits = self.run_census({}, [task('@x/web#test', 'HIT', H1, source='REMOTE')]).collect()
        self.assertEqual((metrics['tests_passed'], metrics['reports'], metrics['report_counts']), (0, 0, {}))
        self.assertEqual(len(hits), 1)

    def test_a_run_report_that_is_not_green_still_fails_the_job(self):
        run = self.run_census({'@x+web#test.json': 3}, [])
        (run.runs / '20260101T000000Z-1' / 'vitest' / '@x+web#test.json').write_text(
            json.dumps(vitest_report('x', 3, failed=1)))
        with self.assertRaisesRegex(census.CensusError, 'not green'):
            run.collect()
        pending = self.run_census({}, [])
        (pending.runs / '20260101T000000Z-1' / 'vitest' / 'a.json').write_text(json.dumps(vitest_report('a', 3, pending=1)))
        with self.assertRaisesRegex(census.CensusError, 'never ran'):
            pending.collect()

    def test_a_red_job_carries_nothing_and_judges_nothing_extra(self):
        run = self.run_census({'@x+web#test.json': 3}, [task('@x/db#test:db', 'HIT', H1, source='REMOTE')], green=False)
        metrics, failed, hits = run.collect()
        self.assertEqual(hits, [])

    def test_collect_without_carry_still_returns_the_old_pair(self):
        run = self.run_census({'@x+web#test.json': 3, '@x+db#test:db.json': 2, '++#test:scripts.json': 1}, [], carry=None)
        self.assertEqual(len(run.collect()), 2)

    def test_without_carry_the_census_is_the_old_one_a_missing_required_report_fails_and_there_are_no_hits(self):
        run = self.run_census({'@x+web#test.json': 3}, [task('@x/db#test:db', 'HIT', H1, source='REMOTE')], carry=None)
        with self.assertRaisesRegex(census.CensusError, 'required test report is missing'):
            run.collect()


class TheCommandLine(CarryCase):
    def main(self, run):
        import contextlib
        import io
        out = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out):
            try:
                census.main([json.dumps(run.request)])
            except SystemExit as stop:
                code = stop.code
        return code, json.loads(out.getvalue())

    def test_the_answer_has_a_carry_key_only_when_it_was_asked_for(self):
        reports = {'@x+web#test.json': 3, '@x+db#test:db.json': 2, '++#test:scripts.json': 1}
        tasks = [task('@x/web#test', 'MISS', H1)]
        code, answer = self.main(self.run_census(reports, tasks, carry=True))
        self.assertEqual((code, sorted(answer)), (0, ['carry', 'failed_tasks', 'metrics']))
        self.assertEqual(answer['carry'], {'hits': []})
        code, answer = self.main(self.run_census(reports, tasks, carry=None))
        self.assertEqual((code, sorted(answer)), (0, ['failed_tasks', 'metrics']))

    def test_carry_must_be_the_boolean_true_when_present(self):
        full = {'@x+web#test.json': 3, '@x+db#test:db.json': 2, '++#test:scripts.json': 1}  # so nothing else can fail
        for bad in (False, 1, 'true', None, []):
            run = self.run_census(full, [], carry=None)
            run.request['carry'] = bad
            with self.subTest(carry=bad):
                code, answer = self.main(run)
                self.assertEqual(code, 1)
                self.assertIn('error', answer)

    def test_hits_are_printed_as_they_are(self):
        code, answer = self.main(self.run_census({}, [task('@x/web#test', 'HIT', H1, source='REMOTE')]))
        self.assertEqual((code, answer['carry']), (0, {'hits': [{'task': '@x/web#test', 'hash': H1}]}))


if __name__ == '__main__':
    unittest.main()
