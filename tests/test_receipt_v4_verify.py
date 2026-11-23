"""Receipt v4, step 6: `desktop-ci verify-receipt` learns schema 4, for a cache-enabled commit only.

The binding condition (PROPOSAL 5.5): a schema 4 receipt is accepted only when the commit's `.desktop-ci.toml` (read from
--repo) has a `[cache]` table, or the caller says `--schema 4`. For any other commit, which is every Argus commit, it
stays refused with the same verdict as before. New cause `carried_refused` (too many carried reports, or a carried
entry's origin commit is older than a change to a `force_full_paths` path), and `--max-carried N`.

The old worlds (tests/golden_harness.worlds(), recorded from c59f0d9) have no `[cache]`, so every case recorded there
keeps its verdict: tests/test_golden_old_receipts.py pins that and this file proves the two worlds explicitly. The
accepting cases live in a new world: MindHive's shape with `[cache]` in the commit's config."""
from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from desktop_ci import config as project_config
from desktop_ci import protocol, receipt
from tests import golden_harness as harness

CACHE_TOML = harness.fixture_bytes('mindhive.desktop-ci.toml').decode() + '\n[cache]\nturbo = "2.9.12"\n'
ORIGIN_JOB, ORIGIN_COMMIT = 'a' * 32, 'b' * 40


def cache_world():
    world = harness.worlds()['mindhive-green']
    world.config_text = CACHE_TOML
    world.config = project_config.parse(CACHE_TOML)
    world.name = 'mindhive-cache'
    return world


def with_profile(world, **extra):
    """The world with a profile file that has extra keys (so a different pin), and a base receipt echoing that pin."""
    raw = json.loads(world.profile_raw)
    raw.update(extra)
    data = (json.dumps(raw, sort_keys=True) + '\n').encode()
    clone = type('World', (), {})()
    clone.__dict__.update(world.__dict__)
    clone.profile_raw = data
    clone.profile = project_config.validate_required(raw)
    clone.pin = harness.sha256(data)
    clone.base = copy.deepcopy(world.base)
    clone.base['required_sha256'] = clone.pin
    return clone


def carried_entry(commit=ORIGIN_COMMIT):
    return {'hash': '9fb6db39ac2c17cb', 'origin_job': ORIGIN_JOB, 'origin_commit': commit}


def v4(world, *, cache='used', carry=2, origin=ORIGIN_COMMIT, change=None):
    """A schema 4 receipt for WORLD that carries CARRY of its reports."""
    value = copy.deepcopy(world.base)
    names = sorted(value['metrics']['report_counts'])[:carry]
    value.update(schema=4, cache=cache, carried={name: carried_entry(origin) for name in names} if cache == 'used' else {})
    if change:
        change(value)
    return value


def run(world, value, *args, repo=None, patched=True):
    raw = (json.dumps(value, sort_keys=True) + '\n').encode()
    record = harness.run_verify(world, raw, extra_args=['--json', *args], repo=repo, patched=patched,
                                profile_path=lambda scratch: _profile(world, scratch))
    return record['exit'], json.loads(record['stdout']) if record['stdout'].strip() else None, record['stderr']


def _profile(world, scratch):
    path = Path(scratch) / 'required.json'
    path.write_bytes(world.profile_raw)
    return str(path)


class NoCacheTableStaysRefused(unittest.TestCase):
    def test_every_recorded_world_has_no_cache_table_and_refuses_schema_4_as_it_always_did(self):
        recorded = harness.json.loads((harness.ROOT / 'tests' / 'golden' / 'old-receipts.json').read_text())['verify']
        for name, world in harness.worlds().items():
            self.assertNotIn('cache', world.config, name)
            if name == 'argus-red':
                continue
            for case, change in (('extra-carried-field', None), ('schema-4-with-carried-no-cache-table', None)):
                with self.subTest(world=name, case=case):
                    old = recorded[name][case]
                    self.assertEqual(old['exit'], 3)
                    self.assertIn('Unexpected response fields', old['stderr'])
                    value = copy.deepcopy(world.base)
                    first = sorted(value['metrics']['report_counts'])[0]
                    value.update(schema=4, cache='used', carried={first: carried_entry()})
                    code, out, err = run(world, value)
                    self.assertEqual((code, out['cause']), (3, 'schema'))
                    self.assertIn('not a well-formed schema 3 result (Unexpected response fields)', err)

    def test_the_schema_4_receipt_is_refused_for_a_commit_that_has_no_toml_at_all(self):
        world = harness.worlds()['mindhive-green']
        value = v4(world)
        raw = (json.dumps(value, sort_keys=True) + '\n').encode()
        with tempfile.TemporaryDirectory(prefix='v4-notoml-') as scratch:
            repo = Path(scratch) / 'repo'
            harness.git(scratch, 'init', '--quiet', '--initial-branch=main', str(repo))
            (repo / 'x').write_text('x')
            harness.git(repo, 'add', '-A')
            harness.git(repo, 'commit', '--quiet', '-m', 'x')
            commit, tree = harness.git(repo, 'rev-parse', 'HEAD'), harness.git(repo, 'rev-parse', 'HEAD^{tree}')
            value.update(commit=commit, tree=tree)
            clone = type('W', (), {})()
            clone.__dict__.update(world.__dict__)
            clone.commit, clone.tree = commit, tree
            code, out, _ = run(clone, value, repo=repo, patched=False)
        self.assertEqual((code, out['cause']), (3, 'schema'))


class CacheEnabledCommit(unittest.TestCase):
    def setUp(self):
        self.world = cache_world()

    def test_a_schema_3_receipt_is_accepted_as_before(self):
        code, out, _ = run(self.world, copy.deepcopy(self.world.base))
        self.assertEqual((code, out['status'], out['cause']), (0, 'green', None))
        self.assertEqual(set(out) - {'status', 'exit', 'cause', 'message', 'project', 'commit', 'operation', 'tree'},
                         {'job_id', 'tests_passed', 'duration_ms'})

    def test_a_green_schema_4_receipt_that_carried_reports_is_accepted_and_says_so(self):
        code, out, err = run(self.world, v4(self.world))
        self.assertEqual((code, out['status'], out['cause']), (0, 'green', None))
        self.assertEqual((out['cache'], out['carried']), ('used', 2))
        self.assertIn('green', err)

    def test_the_recorded_extra_carried_field_case_is_accepted_here_only(self):
        value = copy.deepcopy(self.world.base)
        value.update(schema=4, cache='used', carried={})  # exactly what the recorded change does
        code, out, _ = run(self.world, value)
        self.assertEqual((code, out['cause'], out['cache'], out['carried']), (0, None, 'used', 0))

    def test_cache_modes_unavailable_and_forced_carry_nothing_and_are_accepted(self):
        for mode in ('unavailable', 'forced'):
            with self.subTest(mode=mode):
                code, out, _ = run(self.world, v4(self.world, cache=mode))
                self.assertEqual((code, out['cause'], out['cache'], out['carried']), (0, None, mode, 0))

    def test_a_malformed_schema_4_receipt_is_refused_as_schema(self):
        first = sorted(self.world.base['metrics']['report_counts'])[0]
        bad = {
            'unknown cache mode': lambda r: r.update(cache='maybe'),
            'carried is a list': lambda r: r.update(carried=[]),
            'carried name not in report_counts': lambda r: r.update(carried={'nope.json': carried_entry()}),
            'carried with forced': lambda r: r.update(cache='forced', carried={first: carried_entry()}),
            'carried with unavailable': lambda r: r.update(cache='unavailable', carried={first: carried_entry()}),
            'bad hash': lambda r: r.update(carried={first: {**carried_entry(), 'hash': 'xyz'}}),
            'bad origin job': lambda r: r.update(carried={first: {**carried_entry(), 'origin_job': 'a' * 31}}),
            'bad origin commit': lambda r: r.update(carried={first: {**carried_entry(), 'origin_commit': 'B' * 40}}),
            'extra carried key': lambda r: r.update(carried={first: {**carried_entry(), 'x': 1}}),
            'cache missing': lambda r: r.pop('cache'),
            'carried missing': lambda r: r.pop('carried'),
            'schema 5': lambda r: r.update(schema=5),
        }
        for label, change in bad.items():
            with self.subTest(label):
                code, out, err = run(self.world, v4(self.world, carry=1, change=change))
                self.assertEqual((code, out['cause']), (3, 'schema'), label)

    def test_a_schema_3_receipt_with_the_v4_fields_is_refused_and_so_is_a_schema_4_one_without_them(self):
        value = copy.deepcopy(self.world.base)
        value.update(cache='used', carried={})
        self.assertEqual(run(self.world, value)[1]['cause'], 'schema')
        value = copy.deepcopy(self.world.base)
        value['schema'] = 4
        self.assertEqual(run(self.world, value)[1]['cause'], 'schema')

    def test_a_red_schema_4_receipt_is_red_and_may_not_carry(self):
        def red(r):
            r.update(exit_code=1, steps=[s for s in r['steps'] if s['name'] != 'tracked-source-unchanged'])
            names = [s['name'] for s in r['steps']]
            cut = names.index('application-checks') + 1
            r['steps'] = r['steps'][:cut]
            r['steps'][-1]['exit_code'] = 1

        code, out, _ = run(self.world, v4(self.world, cache='used', carry=0, change=red))
        self.assertEqual((code, out['status'], out['cause']), (1, 'red', 'step_failed'))
        first = sorted(self.world.base['metrics']['report_counts'])[0]
        code, out, _ = run(self.world, v4(self.world, carry=0, change=lambda r: (red(r), r.update(carried={first: carried_entry()}))))
        self.assertEqual((code, out['cause']), (3, 'schema'))

    def test_the_other_checks_still_apply_to_a_schema_4_receipt(self):
        for label, change, cause in (
                ('project', lambda r: r.update(project='other'), 'project_mismatch'),
                ('commit', lambda r: r.update(commit='f' * 40), 'commit_mismatch'),
                ('tree', lambda r: r.update(tree='f' * 40), 'tree_mismatch'),
                ('pin', lambda r: r.update(required_sha256='f' * 64), 'pin_mismatch'),
                ('step', lambda r: r['steps'].pop(3), 'missing_step'),
                ('floor', lambda r: harness.metric('tests_passed', 1)(r), 'census_floor')):
            with self.subTest(label):
                self.assertEqual(run(self.world, v4(self.world, change=change))[1]['cause'], cause)

    def test_carried_reports_count_toward_the_floors_a_short_union_is_a_census_floor(self):
        def short(r):
            name = sorted(r['metrics']['report_counts'])[0]
            r['metrics']['tests_passed'] -= r['metrics']['report_counts'][name]
            del r['metrics']['report_counts'][name]
            r['metrics']['reports'] -= 1
            r['carried'] = {}

        code, out, _ = run(self.world, v4(self.world, change=short))
        self.assertEqual((code, out['cause']), (3, 'census_floor'))


class CarriedRefused(unittest.TestCase):
    def setUp(self):
        self.world = cache_world()

    def test_more_carried_than_the_profile_allows(self):
        world = with_profile(self.world, max_carried=1)
        code, out, err = run(world, v4(world, carry=2))
        self.assertEqual((code, out['cause'], out['status']), (3, 'carried_refused', 'invalid'))
        self.assertIn('carried_refused', err)
        self.assertEqual(err.count('\n'), 1)
        self.assertEqual(run(world, v4(world, carry=1))[0], 0)  # at the limit

    def test_a_profile_with_max_carried_zero_takes_no_carried_report(self):
        world = with_profile(self.world, max_carried=0)
        self.assertEqual(run(world, v4(world, carry=1))[1]['cause'], 'carried_refused')
        self.assertEqual(run(world, v4(world, carry=0))[0], 0)

    def test_the_flag_tightens_the_profile_and_never_loosens_it(self):
        world = with_profile(self.world, max_carried=5)
        self.assertEqual(run(world, v4(world, carry=3), '--max-carried', '2')[1]['cause'], 'carried_refused')
        self.assertEqual(run(world, v4(world, carry=3), '--max-carried', '3')[0], 0)
        tight = with_profile(self.world, max_carried=1)
        self.assertEqual(run(tight, v4(tight, carry=2), '--max-carried', '10')[1]['cause'], 'carried_refused')
        self.assertEqual(run(tight, v4(tight, carry=2), '--max-carried', '64')[1]['cause'], 'carried_refused')

    def test_the_flag_works_without_a_profile_limit_and_zero_means_none(self):
        self.assertEqual(run(self.world, v4(self.world, carry=2), '--max-carried', '1')[1]['cause'], 'carried_refused')
        self.assertEqual(run(self.world, v4(self.world, carry=1), '--max-carried', '0')[1]['cause'], 'carried_refused')
        self.assertEqual(run(self.world, v4(self.world, carry=0), '--max-carried', '0')[0], 0)
        self.assertEqual(run(self.world, v4(self.world, carry=2))[0], 0)  # no limit at all

    def test_the_flag_does_nothing_to_a_receipt_that_carries_nothing(self):
        self.assertEqual(run(self.world, copy.deepcopy(self.world.base), '--max-carried', '0')[0], 0)

    def test_a_bad_flag_is_a_usage_error(self):
        for value in ('-1', '65', 'x', '1.5', '', ' 1', '\u0663', '+3'):
            with self.subTest(value=value):
                record = harness.run_verify(self.world, (json.dumps(self.world.base) + '\n').encode(),
                                            extra_args=['--max-carried', value])
                self.assertEqual(record['exit'], 2, value)
                self.assertEqual(record['stderr'].count('\n'), 1)

    def test_it_comes_after_the_census_and_before_the_writers_own_check(self):
        world = with_profile(self.world, max_carried=1)
        short = v4(world, carry=2, change=lambda r: harness.metric('tests_passed', 1)(r))
        self.assertEqual(run(world, short)[1]['cause'], 'census_floor')
        # the writer's validator also bounds the carried reports, but its message would say schema: this cause wins
        self.assertEqual(run(world, v4(world, carry=2))[1]['cause'], 'carried_refused')

    def test_the_message_names_the_counts_and_not_the_receipts_text(self):
        world = with_profile(self.world, max_carried=1)
        _, out, _ = run(world, v4(world, carry=2))
        self.assertEqual(out['message'], 'the receipt carries 2 reports, at most 1 are allowed')


class ForcedPathsPerOrigin(unittest.TestCase):
    """A carried report is stale if a path the profile forces a full run for changed since the commit that ran it."""

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix='v4-origin-')
        self.addCleanup(self.scratch.cleanup)
        self.repo = Path(self.scratch.name) / 'repo'
        harness.git(self.scratch.name, 'init', '--quiet', '--initial-branch=main', str(self.repo))
        self.commits = {}
        self.step('base', {'packages/x/a.txt': '1', 'packages/y/b.txt': '1', 'docs/readme.md': '1'})
        self.step('docs', {'docs/readme.md': '2'})
        self.step('x', {'packages/x/a.txt': '2'})
        self.step('y', {'packages/y/b.txt': '2'})
        for number in range(6):  # more origins that are fine for packages/x, so some sort before a stale one
            self.step(f'n{number}', {'docs/readme.md': f'n{number}'})
        self.step('head', {'.desktop-ci.toml': CACHE_TOML})
        self.world = cache_world()
        self.tree = harness.git(self.repo, 'rev-parse', 'HEAD^{tree}')

    def step(self, name, files):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        harness.git(self.repo, 'add', '-A')
        harness.git(self.repo, 'commit', '--quiet', '-m', name)
        self.commits[name] = harness.git(self.repo, 'rev-parse', 'HEAD')

    def check(self, paths, origin, *args, limit=None):
        world = with_profile(self.world, force_full_paths=paths, **({} if limit is None else {'max_carried': limit}))
        head = self.commits['head']
        clone = type('W', (), {})()
        clone.__dict__.update(world.__dict__)
        clone.commit, clone.tree = head, self.tree
        value = v4(clone, origin=self.commits.get(origin, origin), change=lambda r: r.update(commit=head, tree=self.tree))
        return run(clone, value, *args, repo=self.repo, patched=False)

    def test_a_forced_path_changed_after_the_origin_refuses(self):
        code, out, err = self.check(['packages/x'], 'base')
        self.assertEqual((code, out['cause']), (3, 'carried_refused'))
        self.assertEqual(out['message'], 'a carried report is older than a change to a forced path')

    def test_a_forced_path_not_changed_since_the_origin_is_accepted(self):
        for origin in ('x', 'y', 'head'):
            with self.subTest(origin=origin):
                self.assertEqual(self.check(['packages/x'], origin)[0], 0)
        self.assertEqual(self.check(['packages/y'], 'x')[1]['cause'], 'carried_refused')

    def test_other_paths_changing_does_not_matter(self):
        self.assertEqual(self.check(['packages/x'], 'docs')[1]['cause'], 'carried_refused')  # x changed after docs
        self.assertEqual(self.check(['docs'], 'n5')[0], 0)  # docs did not change after n5
        self.assertEqual(self.check(['docs'], 'x')[1]['cause'], 'carried_refused')  # but it did after x

    def test_globs_and_several_paths(self):
        self.assertEqual(self.check(['packages/*/a.txt'], 'base')[1]['cause'], 'carried_refused')
        self.assertEqual(self.check(['packages/*/a.txt'], 'x')[0], 0)
        self.assertEqual(self.check(['docs', 'packages/y'], 'x')[1]['cause'], 'carried_refused')

    def test_an_origin_commit_the_repository_does_not_have_is_refused_fail_closed(self):
        code, out, _ = self.check(['packages/x'], 'c' * 40)
        self.assertEqual((code, out['cause']), (3, 'carried_refused'))
        self.assertEqual(out['message'], 'a carried report names an origin commit this repository does not have')

    def test_a_profile_without_forced_paths_needs_no_origin_commit_in_the_repo(self):
        world = self.world
        head = self.commits['head']
        clone = type('W', (), {})()
        clone.__dict__.update(world.__dict__)
        clone.commit, clone.tree = head, self.tree
        value = v4(clone, origin='c' * 40, change=lambda r: r.update(commit=head, tree=self.tree))
        self.assertEqual(run(clone, value, repo=self.repo, patched=False)[0], 0)

    def test_an_object_that_is_not_a_commit_is_not_an_origin(self):
        tree = harness.git(self.repo, 'rev-parse', self.commits['base'] + '^{tree}')
        self.assertEqual(self.check(['packages/x'], tree)[1]['cause'], 'carried_refused')

    def test_every_distinct_origin_is_checked(self):
        world = with_profile(self.world, force_full_paths=['packages/x'])
        head = self.commits['head']
        clone = type('W', (), {})()
        clone.__dict__.update(world.__dict__)
        clone.commit, clone.tree = head, self.tree

        def two(stale, fine):
            def change(r):
                r.update(commit=head, tree=self.tree)
                first, second = sorted(r['carried'])
                r['carried'][first] = carried_entry(self.commits[fine])
                r['carried'][second] = carried_entry(self.commits[stale])
            return change

        pairs = [(stale, fine) for stale in ('base', 'docs') for fine in ('x', 'y', 'head', 'n0', 'n1', 'n2', 'n3', 'n4', 'n5')]
        # the one that is stale must be found whether or not it sorts first among the origins; the commit ids are fixed
        # by the fixed dates, so this test fails loudly if no pair has the fine origin sorting first
        self.assertTrue(any(self.commits[fine] < self.commits[stale] for stale, fine in pairs))
        for stale, fine in pairs:
            with self.subTest(stale=stale, fine=fine):
                got = run(clone, v4(clone, change=two(stale, fine)), repo=self.repo, patched=False)
                self.assertEqual(got[1]['cause'], 'carried_refused')

    def test_the_limit_is_checked_before_git_is_asked(self):
        code, out, _ = self.check(['packages/x'], 'c' * 40, limit=1)
        self.assertEqual(out['message'], 'the receipt carries 2 reports, at most 1 are allowed')

    def test_a_schema_3_receipt_is_never_checked_against_forced_paths(self):
        world = with_profile(self.world, force_full_paths=['packages/x'])
        head = self.commits['head']
        clone = type('W', (), {})()
        clone.__dict__.update(world.__dict__)
        clone.commit, clone.tree = head, self.tree
        value = copy.deepcopy(clone.base)
        value.update(commit=head, tree=self.tree)
        self.assertEqual(run(clone, value, repo=self.repo, patched=False)[0], 0)


class SchemaFlag(unittest.TestCase):
    """A caller with no checkout of the config can say the job was a cache job: --schema 4."""

    def test_schema_4_is_accepted_for_a_commit_whose_config_has_no_cache_table_when_the_caller_says_so(self):
        world = harness.worlds()['mindhive-green']
        value = v4(world)
        self.assertEqual(run(world, value)[1]['cause'], 'schema')
        code, out, _ = run(world, value, '--schema', '4')
        self.assertEqual((code, out['cause'], out['cache']), (0, None, 'used'))

    def test_schema_3_receipts_are_unchanged_by_the_flag_and_other_values_are_usage_errors(self):
        world = harness.worlds()['mindhive-green']
        self.assertEqual(run(world, copy.deepcopy(world.base), '--schema', '4')[0], 0)
        for value in ('3', '5', 'x', ''):
            record = harness.run_verify(world, (json.dumps(world.base) + '\n').encode(), extra_args=['--schema', value])
            self.assertEqual(record['exit'], 2, value)

    def test_the_profile_alone_never_turns_schema_4_on(self):
        world = with_profile(harness.worlds()['mindhive-green'], max_carried=5)
        self.assertEqual(run(world, v4(world))[1]['cause'], 'schema')


class Contract(unittest.TestCase):
    def test_the_stable_causes_gain_exactly_one(self):
        self.assertEqual(receipt.CAUSES, ('commit_mismatch', 'tree_mismatch', 'pin_mismatch', 'project_mismatch',
                                          'missing_step', 'step_failed', 'census_floor', 'schema', 'carried_refused'))

    def test_the_help_text_documents_the_new_cause_and_flags(self):
        for word in ('carried_refused', '--max-carried', '--schema', 'force_full_paths'):
            self.assertIn(word, receipt.__doc__)

    def test_the_writers_validator_agrees_with_what_verify_accepts(self):
        world = cache_world()
        value = v4(world)
        expected = {name: value[name] for name in protocol.IDENTITIES}
        expected.update(commit=world.commit, tree=world.tree, operation='checks', step_names=world.steps,
                        census_required=True, project=world.project, required=world.profile, required_sha256=world.pin,
                        schema=4, force=False)
        protocol.validate_result(json.dumps(value).encode(), expected, 0)


if __name__ == '__main__':
    unittest.main()
