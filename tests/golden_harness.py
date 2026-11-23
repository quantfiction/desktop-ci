"""Golden records of what the tool says today about receipts, censuses and configs of jobs that do not use the cache.

Receipt v4 (carried reports, forced runs, the nightly) must not change one byte of what an old (schema 3) receipt, a
census without a carry request, a config without `[cache]`, or a profile without the new optional fields produces.
This module plays those inputs through the code and returns plain data; `tests/golden/old-receipts.json` holds what
the code at base commit c59f0d9 (before any receipt v4 change) returned, and `tests/test_golden_old_receipts.py`
holds today's code to it.

    python3 -m tests.golden_harness > tests/golden/old-receipts.json     # record (only ever from a base worktree)

Two shapes are covered everywhere, because the two callers differ:

* Argus: the REAL receipt of job 2851eeb9 (commit 9d16abbd, 5,343 tests, 16 reports), the REAL red of job fcf2bf8b,
  the REAL `required.json` the green was pinned to and the REAL `.desktop-ci.toml`, all copied read-only from the
  Argus lead's state (`tests/fixtures/argus-*`). `census = "preflight-history"`.
* MindHive: its shipped `.desktop-ci.toml` and `desktop-required.json` (33 reports) with a receipt built from them,
  since this host holds no MindHive result file. `census = "preflight-history"`.

The fixtures are frozen copies on purpose: editing an example must not move a golden.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch

from desktop_ci import config as project_config
from desktop_ci import protocol, receipt
from tests.helpers import ROOT, load_module, sample_config

FIXTURES = ROOT / 'tests' / 'fixtures'
HEX40 = 'f' * 40
GIT_ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
           'GIT_COMMITTER_EMAIL': 't@t', 'GIT_AUTHOR_DATE': '2026-01-01T00:00:00Z',
           'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}


def fixture_bytes(name):
    return (FIXTURES / name).read_bytes()


def fixture_json(name):
    return json.loads(fixture_bytes(name))


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


# ---- worlds: one per shape ----------------------------------------------------------------------------------

class World:
    """A project's frozen config and profile and a base receipt for it (green unless it is the red world)."""

    def __init__(self, name, project, config_file, profile_file, base, repo_commit=None, repo_tree=None):
        self.name, self.project = name, project
        self.config_text = fixture_bytes(config_file).decode()
        self.config = project_config.parse(self.config_text)
        self.profile_raw = fixture_bytes(profile_file)
        self.profile = project_config.validate_required(json.loads(self.profile_raw))
        self.pin = sha256(self.profile_raw)
        self.base = base
        self.commit, self.tree = base['commit'], base['tree']
        self.steps = project_config.step_names(self.config, 'checks')


def mindhive_counts(profile):
    """Deterministic per-report counts that satisfy MindHive's real floors (33 reports, 27 of them at least 1, 1000 tests)."""
    counts = {}
    for index, (name, floor) in enumerate(sorted(profile['required_reports'].items())):
        counts[name] = (60 + (index * 13) % 40) if floor else 3
    return counts


def build_mindhive_receipt(world_profile, pin, steps):
    counts = mindhive_counts(world_profile)
    return {'schema': 3, 'status': 'complete', 'project': 'mindhive', 'operation': 'checks',
            'job_id': '0123456789abcdef0123456789abcdef', 'nonce': 'a' * 64, 'commit': '1' * 40, 'tree': '2' * 40,
            'lock_sha256': 'b' * 64, 'profile_sha256': 'c' * 64,
            'runner_id': '01234567-89ab-cdef-0123-456789abcdef', 'required_sha256': pin, 'exit_code': 0,
            'duration_ms': 1175000, 'failed_tasks': [],
            'steps': [{'name': n, 'exit_code': 0, 'duration_ms': 1000 + i} for i, n in enumerate(steps)],
            'metrics': {'lint_s': 90, 'typecheck_s': 100, 'test_s': 900, 'tests_passed': sum(counts.values()),
                        'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0, 'reports': len(counts),
                        'cache_hits': 12, 'cache_misses': 30, 'failed_tests': [], 'report_counts': counts}}


def worlds():
    out = {}
    out['argus-green'] = World('argus-green', 'argus', 'argus.desktop-ci.toml', 'argus-required.json',
                               fixture_json('argus-receipt-green-9d16abbd.json'))
    out['argus-red'] = World('argus-red', 'argus', 'argus.desktop-ci.toml', 'argus-required.json',
                             fixture_json('argus-receipt-red-adc6d7ed.json'))
    mindhive_profile = project_config.validate_required(json.loads(fixture_bytes('mindhive-required.json')))
    config = project_config.parse(fixture_bytes('mindhive.desktop-ci.toml').decode())
    steps = project_config.step_names(config, 'checks')
    out['mindhive-green'] = World('mindhive-green', 'mindhive', 'mindhive.desktop-ci.toml', 'mindhive-required.json',
                                  build_mindhive_receipt(mindhive_profile, sha256(fixture_bytes('mindhive-required.json')), steps))
    return out


# ---- the verify-receipt corpus --------------------------------------------------------------------------------

def metric(key, value):
    def change(r):
        r['metrics'][key] = value
    return change


def first_report(r):
    return sorted(r['metrics']['report_counts'])[0]


def drop_first_report(r):
    counts = r['metrics']['report_counts']
    gone = counts.pop(first_report(r))
    r['metrics']['reports'] = len(counts)
    r['metrics']['tests_passed'] -= gone


def lower_first_report(r):
    name = first_report(r)
    r['metrics']['report_counts'][name] = 0
    r['metrics']['tests_passed'] = sum(r['metrics']['report_counts'].values())


def zero_floor_overrun(r):
    r['metrics']['tests_passed'] += 1  # the manifest no longer adds up


def drop_step(name):
    def change(r):
        r['steps'] = [s for s in r['steps'] if s['name'] != name]
    return change


def drop_step_at(index):
    def change(r):
        del r['steps'][index]
    return change


def fail_step(name):
    def change(r):
        for s in r['steps']:
            if s['name'] == name:
                s['exit_code'] = 1
    return change


def swap_steps(r):
    r['steps'][3], r['steps'][4] = r['steps'][4], r['steps'][3]


def set_field(key, value):
    def change(r):
        r[key] = value
    return change


def delete_field(key):
    def change(r):
        del r[key]
    return change


def rename_step(r):
    r['steps'][3]['name'] = 'not-the-project-step'


def all_changes(*changes):
    def change(r):
        for each in changes:
            each(r)
    return change


def green_cases():
    return [
        ('green', None),
        ('green-with-task-times', metric('task_times', [{'task': 'a#test', 'cache': 'MISS', 'seconds': 9, 'exit_code': 0},
                                                       {'task': 'a#lint', 'cache': 'HIT', 'seconds': 0, 'exit_code': 0}])),
        ('bad-task-times', metric('task_times', [{'task': 'a#test', 'cache': 'MAYBE', 'seconds': 9, 'exit_code': 0}])),
        ('other-project-in-receipt', set_field('project', 'other')),
        ('other-commit-in-receipt', set_field('commit', 'e' * 40)),
        ('other-tree-in-receipt', set_field('tree', 'e' * 40)),
        ('pin-in-receipt-is-another-profile', set_field('required_sha256', '9' * 64)),
        ('pin-is-null', set_field('required_sha256', None)),
        ('operation-warm-receipt', set_field('operation', 'warm')),
        ('operation-bisect-receipt', set_field('operation', 'bisect')),
        ('schema-4-receipt', set_field('schema', 4)),
        ('schema-2-receipt', set_field('schema', 2)),
        ('status-incomplete', set_field('status', 'running')),
        ('extra-field', set_field('cache', 'used')),
        # Binding condition for step 6 (PROPOSAL 5.5): the commit's toml has no [cache] table, so a schema 4 receipt with
        # carried reports stays refused after verify-receipt learns schema 4.
        ('schema-4-with-carried-no-cache-table', lambda r: r.update(
            schema=4, cache='used', carried={first_report(r): {'hash': '9fb6db39ac2c17cb', 'origin_job': 'a' * 32,
                                                              'origin_commit': 'b' * 40}})),
        ('extra-carried-field', all_changes(set_field('schema', 4), set_field('cache', 'used'), set_field('carried', {}))),
        ('missing-field', delete_field('runner_id')),
        ('missing-metrics', delete_field('metrics')),
        ('exit-code-float', set_field('exit_code', 0.0)),
        ('no-steps', set_field('steps', [])),
        ('step-missing-application-checks', drop_step('application-checks')),
        ('step-missing-network-proof', drop_step('network-proof')),
        ('step-missing-last', drop_step('tracked-source-unchanged')),
        ('step-missing-toolchain-verify', drop_step('toolchain-verify')),
        ('step-missing-a-project-step', drop_step_at(3)),
        ('step-renamed', rename_step),
        ('steps-out-of-order', swap_steps),
        ('green-but-a-step-failed', fail_step('network-proof')),
        ('green-but-failed-tasks', set_field('failed_tasks', ['@x/app#test'])),
        ('metrics-no-timing', metric('lint_s', None)),
        ('metrics-tests-failed', metric('tests_failed', 1)),
        ('metrics-critical-skipped', metric('critical_skipped', 2)),
        ('metrics-failed-test-listed', metric('failed_tests', ['@x/app#test :: a.test.ts :: works'])),
        ('metrics-below-the-floor', all_changes(lower_first_report, metric('tests_passed', 10))),
        ('metrics-report-dropped', drop_first_report),
        ('metrics-report-at-zero', lower_first_report),
        ('metrics-manifest-does-not-add-up', zero_floor_overrun),
        ('metrics-reports-count-wrong', metric('reports', 99)),
        ('metrics-no-manifest', metric('report_counts', None)),
        ('metrics-unknown-field', metric('carried_reports', 3)),
        ('metrics-negative-count', metric('tests_pending', -1)),
        ('duration-too-long', set_field('duration_ms', 3 * 3600 * 1000)),
        ('job-id-malformed', set_field('job_id', 'xyz')),
    ]


def red_changes():
    return [
        ('red', None),
        ('red-steps-do-not-show-it', lambda r: r['steps'][-1].update(exit_code=0)),
        ('red-with-extra-field', set_field('cache', 'forced')),
        ('red-with-malformed-metrics', metric('lint_s', 'x')),
        ('red-with-thin-census-is-still-red', metric('tests_passed', 1)),
    ]


def run_verify(world, receipt_bytes, *, extra_args=None, operation=None, profile_path=None, repo=None, patched=True,
               commit=None, project=None, file_setup=None):
    """verify-receipt, the whole command, in-process: (exit, stdout, stderr)."""
    with tempfile.TemporaryDirectory(prefix='golden-verify-') as scratch:
        scratch = Path(scratch)
        path = scratch / 'receipt.json'
        if file_setup:
            file_setup(path)
        elif receipt_bytes is not None:
            path.write_bytes(receipt_bytes)
        require = scratch / 'required.json'
        if profile_path is None:
            require.write_bytes(world.profile_raw)
        else:
            require = Path(profile_path(scratch))
        argv = ['--receipt', str(path), '--require', str(require), '--project', project or world.project,
                '--commit', commit or world.commit, '--repo', str(repo or scratch)]
        if operation:
            argv += ['--operation', operation]
        argv += extra_args or []
        out, err = io.StringIO(), io.StringIO()
        facts = patch.object(receipt, 'repo_facts', lambda r, c: (world.tree, world.config)) if patched else contextlib.nullcontext()
        with facts, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = receipt.main(argv)
        norm = lambda text: text.replace(str(scratch), '<scratch>')
        return {'exit': code, 'stdout': norm(out.getvalue()), 'stderr': norm(err.getvalue())}


def writer_outcome(world, value):
    """What the writer's own validator says about VALUE as the result of this world's job: 'ok' or its message."""
    if type(value) is not dict:
        return 'not an object'
    try:
        expected = {name: value[name] for name in protocol.IDENTITIES}
    except (KeyError, TypeError):
        return 'identity missing'
    expected.update(commit=world.commit, tree=world.tree, operation='checks', step_names=world.steps,
                    census_required=True, project=world.project, required=world.profile, required_sha256=world.pin)
    try:
        protocol.validate_result(json.dumps(value).encode(), expected, 0)
    except protocol.ResultError as error:
        return 'refused: ' + str(error)
    except Exception as error:  # noqa: BLE001  (a raise is itself a behavior to keep)
        return 'raised ' + type(error).__name__
    return 'ok'


def case_record(world, name, change, *, json_flag=True):
    value = copy.deepcopy(world.base)
    if change:
        change(value)
    raw = world_bytes(world, name, value, change)
    record = run_verify(world, raw, extra_args=['--json'] if json_flag else None)
    record['writer'] = writer_outcome(world, value)
    return record


def world_bytes(world, name, value, change):
    """The exact base bytes for an unchanged real receipt, else the serialized change."""
    if change is None and world.name.startswith('argus'):
        return fixture_bytes('argus-receipt-green-9d16abbd.json' if world.name == 'argus-green'
                             else 'argus-receipt-red-adc6d7ed.json')
    return (json.dumps(value, sort_keys=True) + '\n').encode()


def file_cases(world):
    """Receipt files that are not receipts, and arguments that are not usable: no receipt value to mutate."""
    good = world_bytes(world, 'green', copy.deepcopy(world.base), None)
    dup = good.replace(b'{', b'{"schema": 3, ', 1)

    def symlink(path):
        target = path.parent / 'real.json'
        target.write_bytes(good)
        path.symlink_to(target)

    def a_directory(path):
        path.mkdir()

    other_profile = lambda scratch: _write(scratch / 'other.json', world.profile_raw + b'\n')
    empty_reports = lambda scratch: _write(scratch / 'empty.json', json.dumps(
        {**json.loads(world.profile_raw), 'required_reports': {}}).encode())
    bad_profile = lambda scratch: _write(scratch / 'bad.json', b'{not json')
    old_version = lambda scratch: _write(scratch / 'v2.json', json.dumps({**json.loads(world.profile_raw), 'version': 2}).encode())
    missing_profile = lambda scratch: str(scratch / 'absent.json')
    return {
        'not-json': run_verify(world, b'{nope'),
        'empty-file': run_verify(world, b''),
        'json-list': run_verify(world, b'[]\n'),
        'duplicate-key': run_verify(world, dup),
        'oversized': run_verify(world, b' ' * (protocol.MAX_RESULT_BYTES + 1)),
        'symlink': run_verify(world, None, file_setup=symlink),
        'directory': run_verify(world, None, file_setup=a_directory),
        'missing-file': run_verify(world, None, file_setup=lambda path: None),
        'bad-project-argument': run_verify(world, good, project='Bad_Name'),
        'bad-commit-argument': run_verify(world, good, commit='abc123'),
        'wrong-project-argument': run_verify(world, good, project='zzz'),
        'wrong-commit-argument': run_verify(world, good, commit='e' * 40),
        'operation-warm-argument': run_verify(world, good, operation='warm'),
        'operation-bisect-argument': run_verify(world, good, extra_args=['--operation', 'bisect']),
        'unknown-argument': run_verify(world, good, extra_args=['--nope']),
        'profile-is-another-file': run_verify(world, good, profile_path=other_profile),
        'profile-without-report-floors': run_verify(world, good, profile_path=empty_reports),
        'profile-not-json': run_verify(world, good, profile_path=bad_profile),
        'profile-version-2': run_verify(world, good, profile_path=old_version),
        'profile-missing': run_verify(world, good, profile_path=missing_profile),
        'green-no-json-flag': run_verify(world, good),
    }


def _write(path, data):
    Path(path).write_bytes(data)
    return str(path)


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def real_git_cases(world):
    """The git-facing paths, unpatched: a real repository that has (or lacks) the commit, with fixed dates and so a
    fixed commit id."""
    out = {}
    with tempfile.TemporaryDirectory(prefix='golden-git-') as scratch:
        repo = Path(scratch) / 'repo'
        git(scratch, 'init', '--quiet', '--initial-branch=main', str(repo))
        (repo / '.desktop-ci.toml').write_text(world.config_text)
        git(repo, 'add', '-A')
        git(repo, 'commit', '--quiet', '-m', 'fixture')
        commit, tree = git(repo, 'rev-parse', 'HEAD'), git(repo, 'rev-parse', 'HEAD^{tree}')
        out['commit-id'] = commit
        steps = world.steps
        value = copy.deepcopy(world.base)
        value.update(commit=commit, tree=tree)
        clone = type('Clone', (), {})()
        clone.__dict__.update(world.__dict__)
        clone.commit, clone.tree = commit, tree
        raw = (json.dumps(value, sort_keys=True) + '\n').encode()
        out['green-in-a-repo-that-has-the-commit'] = run_verify(clone, raw, repo=repo, patched=False, extra_args=['--json'])
        wrong_tree = copy.deepcopy(value)
        wrong_tree['tree'] = 'e' * 40
        out['wrong-tree-in-a-repo'] = run_verify(clone, (json.dumps(wrong_tree, sort_keys=True) + '\n').encode(), repo=repo,
                                                 patched=False, extra_args=['--json'])
        out['commit-the-repo-lacks'] = run_verify(world, raw, repo=repo, patched=False, extra_args=['--json'])
        wrong_steps = copy.deepcopy(value)
        wrong_steps['steps'] = [s for s in wrong_steps['steps'] if s['name'] != steps[3]]
        out['project-step-missing-in-a-repo'] = run_verify(clone, (json.dumps(wrong_steps, sort_keys=True) + '\n').encode(),
                                                           repo=repo, patched=False, extra_args=['--json'])
    return out


def verify_corpus():
    corpus = {}
    for name, world in worlds().items():
        cases = red_changes() if name == 'argus-red' else green_cases()
        if name == 'mindhive-green':
            cases = cases + [('red-mindhive', all_changes(set_field('exit_code', 1), fail_step('application-checks'),
                                                          drop_step('source-identity'), drop_step('tracked-source-unchanged')))]
        elif name == 'argus-green':
            cases = cases + [('red-argus-synthetic', all_changes(set_field('exit_code', 1), fail_step('install'),
                                                                 lambda r: r.update(steps=r['steps'][:4])))]
        section = {}
        for case, change in cases:
            section[case] = case_record(world, case, change)
        for case, change in cases[:1]:
            section[case + '-plain-output'] = case_record(world, case, change, json_flag=False)
        section.update(file_cases(world))
        section.update(real_git_cases(world))
        corpus[name] = section
    return corpus


# ---- the census ------------------------------------------------------------------------------------------------

def load_census():
    return load_module('golden_census', ROOT / 'desktop_ci' / 'guest' / 'census.py')


def vitest_report(name, passed, *, failed=0, skipped=0, pending=0, suite='a.test.ts', root='/repo/packages/x'):
    results = [{'status': 'passed', 'name': f'{root}/{suite}', 'assertionResults': (
        [{'status': 'passed'}] * passed + [{'status': 'failed'}] * failed
        + [{'status': 'skipped'}] * skipped + [{'status': 'pending'}] * pending)}]
    if failed:
        results[0]['status'] = 'failed'
    return {'numPassedTests': passed, 'numFailedTests': failed, 'numPendingTests': skipped, 'numTodoTests': 0,
            'numTotalTests': passed + failed + skipped + pending, 'numFailedTestSuites': 1 if failed else 0,
            'success': not failed, 'testResults': results}


def summary_task(task_id, status, exit_code=0, seconds=1, hash_='9fb6db39ac2c17cb'):
    return {'taskId': task_id, 'hash': hash_, 'cache': {'status': status, 'source': 'REMOTE' if status == 'HIT' else 'LOCAL'},
            'execution': {'startTime': 1000, 'endTime': 1000 + seconds * 1000, 'exitCode': exit_code}}


def census_shapes():
    argus = fixture_json('argus-receipt-green-9d16abbd.json')['metrics']['report_counts']
    argus_profile = project_config.validate_required(json.loads(fixture_bytes('argus-required.json')))
    mind_profile = project_config.validate_required(json.loads(fixture_bytes('mindhive-required.json')))
    return {'argus': (argus_profile, dict(argus)), 'mindhive': (mind_profile, mindhive_counts(mind_profile)),
            'no-profile': ({'required_reports': {}, 'critical_suite_pattern': None}, {'@x+web#test.json': 7, '@x+web#test:db.json': 5})}


def history_rows(commit, log_dir, *, phases=('lint', 'typecheck', 'test'), mode='fail_fast', failed=None):
    # MODE is 'fail_fast' for a `checks` job and 'all' for `warm`
    rows = []
    for phase in phases:
        row = {'only': phase, 'mode': mode, 'sha': commit[:12], 'build_s': None, phase + '_s': 10,
               'cache_hits': 3, 'cache_misses': 4}
        if phase == 'test':
            row['log_dir'] = log_dir
        if failed and phase == failed[0]:
            row['failed_tasks'] = failed[1]
            row['failed_tests'] = [{'task': failed[1][0], 'file': 'a.test.ts', 'name': 'works'}]
        rows.append(row)
    return rows


def census_scenarios():
    """name -> (shape, operation, green, build(counts) -> spec); spec says what the checkout holds."""
    def plain(counts):
        return {'reports': {n: vitest_report(n, c) for n, c in counts.items()}}

    def with_summaries(counts):
        spec = plain(counts)
        tasks = [summary_task(n.replace('+', '/').removesuffix('.json'), 'HIT' if i % 2 else 'MISS', seconds=i + 1,
                              hash_='%016x' % (i + 1)) for i, n in enumerate(sorted(counts))]
        spec['summaries'] = {'3MDdSULHzg5Z0vljMGCQAmdZlDJ.json': {'tasks': tasks}}
        return spec

    def hit_without_report(counts):
        spec = with_summaries(counts)
        spec['reports'].pop(sorted(counts)[0])  # a HIT test task that wrote no report
        return spec

    def below_floor(counts):
        spec = plain(counts)
        name = sorted(counts)[0]
        spec['reports'][name] = vitest_report(name, 0)
        return spec

    def extra_report(counts):
        spec = plain(counts)
        spec['reports']['@new+suite#test.json'] = vitest_report('x', 4)
        return spec

    def skipped_critical(counts):
        spec = plain(counts)
        name = sorted(counts)[-1]
        spec['reports'][name] = vitest_report(name, counts[name], skipped=2, suite='auth.test.ts')
        return spec

    def pending(counts):
        spec = plain(counts)
        name = sorted(counts)[0]
        spec['reports'][name] = vitest_report(name, counts[name], pending=1)
        return spec

    def red_failed(counts):
        spec = plain(counts)
        name = sorted(counts)[0]
        spec['reports'][name] = vitest_report(name, counts[name], failed=1)
        spec['failed'] = ('test', ['@x/app#test'])
        return spec

    def one_phase(counts):
        return {'reports': {}, 'phases': ('lint',), 'failed': ('lint', ['@x/app#lint'])}

    def other_commit(counts):
        spec = plain(counts)
        spec['sha'] = 'a' * 12
        return spec

    def no_history(counts):
        spec = plain(counts)
        spec['no_history'] = True
        return spec

    def bad_json_report(counts):
        spec = plain(counts)
        spec['raw'] = {sorted(counts)[0]: b'{bad'}
        return spec

    def summary_noise(counts):
        spec = with_summaries(counts)
        spec['summaries']['zzzzzzzzzz.json'] = {'tasks': [{'taskId': 'bad id', 'cache': {'status': 'HIT'}}, 7, None]}
        spec['raw_summaries'] = {'yyyyyyyyyy.json': b'{bad'}
        return spec

    out = {}
    for shape in ('argus', 'mindhive', 'no-profile'):
        out.update({
            f'{shape}/green': (shape, 'checks', True, plain),
            f'{shape}/green-with-summaries': (shape, 'checks', True, with_summaries),
            f'{shape}/green-warm': (shape, 'warm', True, plain),
            f'{shape}/green-extra-report': (shape, 'checks', True, extra_report),
            f'{shape}/green-skipped-critical': (shape, 'checks', True, skipped_critical),
            f'{shape}/green-summary-noise': (shape, 'checks', True, summary_noise),
            f'{shape}/hit-test-task-without-report': (shape, 'checks', True, hit_without_report),
            f'{shape}/report-below-floor': (shape, 'checks', True, below_floor),
            f'{shape}/pending-record': (shape, 'checks', True, pending),
            f'{shape}/bad-report-json': (shape, 'checks', True, bad_json_report),
            f'{shape}/history-other-commit': (shape, 'checks', True, other_commit),
            f'{shape}/no-history': (shape, 'checks', True, no_history),
            f'{shape}/red-failed-test': (shape, 'checks', False, red_failed),
            f'{shape}/red-one-phase': (shape, 'checks', False, one_phase),
            f'{shape}/red-warm': (shape, 'warm', False, red_failed),
        })
    return out


def build_checkout(root, spec, commit, operation='checks'):
    root = Path(root)
    repo, runs = root / 'repo', root / 'runs'
    log_dir = runs / '20260101T000000Z-1'
    (log_dir / 'vitest').mkdir(parents=True)
    repo.mkdir()
    for name, report in spec.get('reports', {}).items():
        (log_dir / 'vitest' / name).write_text(json.dumps(report))
    for name, raw in spec.get('raw', {}).items():
        (log_dir / 'vitest' / name).write_bytes(raw)
    if not spec.get('no_history'):
        rows = history_rows(spec.get('sha', commit), str(log_dir), phases=spec.get('phases', ('lint', 'typecheck', 'test')),
                            failed=spec.get('failed'), mode='all' if operation == 'warm' else 'fail_fast')
        (repo / '.preflight-history.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    if spec.get('summaries') or spec.get('raw_summaries'):
        (repo / '.turbo' / 'runs').mkdir(parents=True)
        for name, summary in spec.get('summaries', {}).items():
            (repo / '.turbo' / 'runs' / name).write_text(json.dumps(summary))
        for name, raw in spec.get('raw_summaries', {}).items():
            (repo / '.turbo' / 'runs' / name).write_bytes(raw)
    return repo, runs


def census_record(census, name, scenario, profiles):
    shape, operation, green, build = scenario
    profile, counts = profiles[shape]
    commit = 'ab' * 20
    with tempfile.TemporaryDirectory(prefix='golden-census-') as scratch:
        # The reports are named by the profile's own names (and, for no-profile, the shape's), so `required_reports`
        # of the real profiles is exercised with the real names.
        repo, runs = build_checkout(scratch, build(counts), commit, operation)
        argument = json.dumps({'repo': str(repo), 'commit': commit, 'operation': operation, 'green': green,
                               'profile': profile, 'runs_root': str(runs)})
        out = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out):
            try:
                census.main([argument])
            except SystemExit as stop:
                code = stop.code
        return {'exit': code, 'stdout': out.getvalue().replace(str(scratch), '<scratch>')}


def census_corpus():
    census = load_census()
    profiles = census_shapes()
    return {name: census_record(census, name, scenario, profiles) for name, scenario in census_scenarios().items()}


# ---- configs and profiles ---------------------------------------------------------------------------------------

def config_corpus():
    out = {'configs': {}, 'profiles': {}}
    for name in ('argus.desktop-ci.toml', 'argus-census-none.desktop-ci.toml', 'mindhive.desktop-ci.toml'):
        config = project_config.parse(fixture_bytes(name).decode())
        out['configs'][name] = {'config_sha256': project_config.config_sha256(config),
                                'steps': {op: project_config.step_names(config, op) for op in project_config.OPERATIONS
                                          if op != 'bisect' or config['bisect']},
                                'keys': sorted(config)}
    sample = sample_config()
    out['configs']['sample'] = {'config_sha256': project_config.config_sha256(sample), 'keys': sorted(sample)}
    for name in ('argus-required.json', 'mindhive-required.json'):
        raw = fixture_bytes(name)
        normalized = project_config.validate_required(json.loads(raw))
        out['profiles'][name] = {'file_sha256': sha256(raw), 'normalized': normalized,
                                 'normalized_sha256': sha256(json.dumps(normalized, sort_keys=True).encode())}
    return out


# ---- the controller --------------------------------------------------------------------------------------------

def controller_corpus():
    """What `desktop-ci run` sends and expects for a job with no cache and no force: the request's keys, the guest
    files, the `expected` dict's keys, and the result file's bytes (identities normalized). Recorded for a run without
    `--require` and for runs held to each shape's profile."""
    import argparse
    from desktop_ci import remote, source

    out = {}
    mindhive_lock = 'repositories/mindhive/.git/overseer-desktop.lock'  # what Argus passes in DESKTOP_CI_LOCKS
    for name, toml, profile_file, lock_env, lock_args in (
            ('demo-no-profile', None, None, {}, []),
            ('argus', 'argus.desktop-ci.toml', 'argus-required.json', {}, []),
            ('mindhive', 'mindhive.desktop-ci.toml', 'mindhive-required.json', {}, []),
            # Argus's real invocation: DESKTOP_CI_LOCKS names MindHive's overseer lock on every run.
            ('argus-with-desktop-ci-locks', 'argus.desktop-ci.toml', 'argus-required.json',
             {'DESKTOP_CI_LOCKS': '<scratch>/' + mindhive_lock}, []),
            # every source of a lock at once, twice-named and out of order: the set, the order and the stderr lines
            ('argus-with-every-lock-source', 'argus.desktop-ci.toml', 'argus-required.json',
             {'DESKTOP_CI_LOCKS': '<scratch>/' + mindhive_lock + ':<scratch>/z.lock',
              'BATCH_GATE_DESKTOP_LOCK': '<scratch>/' + mindhive_lock + ':<scratch>/a.lock'},
             ['<scratch>/m.lock', '<scratch>/z.lock'])):
        with tempfile.TemporaryDirectory(prefix='golden-controller-') as scratch:
            scratch = Path(scratch)
            repo = scratch / 'repo'
            repo.mkdir()
            source.git(repo, 'init', '--quiet', '--template=', '--initial-branch=fixture')
            source.git(repo, 'config', 'user.name', 'g')
            source.git(repo, 'config', 'user.email', 'g@example.invalid')
            (repo / 'pnpm-lock.yaml').write_text("lockfileVersion: '9.0'\n")
            text = fixture_bytes(toml).decode() if toml else CONTROLLER_TOML
            (repo / '.desktop-ci.toml').write_text(text)
            source.git(repo, 'add', '--all')
            source.git(repo, 'commit', '--quiet', '-m', 'fixture')
            sha = source.git(repo, 'rev-parse', 'HEAD').decode().strip()
            config = project_config.parse(text)
            require = None
            if profile_file:
                require = scratch / 'required.json'
                require.write_bytes(fixture_bytes(profile_file))
            seen = {}

            def transport(host, command, data, timeout, on_line=None, config=config, seen=seen):
                request = json.loads(data)
                seen['request'] = request
                names = project_config.step_names(config, request['operation'])
                counts = ({'web.json': 3} if not request['required'] else
                          (mindhive_counts(request['required']) if request['project'] == 'mindhive'
                           else fixture_json('argus-receipt-green-9d16abbd.json')['metrics']['report_counts']))
                manifest = request['manifest']
                value = {'schema': 3, 'status': 'complete', 'project': request['project'],
                         'required_sha256': request['required_sha256'], 'job_id': request['job_id'],
                         'nonce': request['nonce'], 'commit': manifest['commit'], 'tree': manifest['tree'],
                         'lock_sha256': manifest['lock_sha256'], 'profile_sha256': request['profile_sha256'],
                         'operation': request['operation'], 'runner_id': request['runner_id'], 'exit_code': 0,
                         'duration_ms': 1000, 'failed_tasks': [],
                         'steps': [{'name': n, 'exit_code': 0, 'duration_ms': 1} for n in names],
                         'metrics': {'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': sum(counts.values()),
                                     'tests_failed': 0, 'tests_pending': 0, 'critical_skipped': 0, 'reports': len(counts),
                                     'report_counts': counts, 'cache_hits': 0, 'cache_misses': 4, 'failed_tests': []}}
                return 0, ['CI_DESKTOP_STAGE: source-import', 'CI_DESKTOP_RESULT: ' + json.dumps(value)]

            expected_seen = {}
            real_validate = protocol.validate_result

            def spy(raw, expected, status):
                expected_seen.update({key: type(value).__name__ for key, value in sorted(expected.items())})
                return real_validate(raw, expected, status)

            result_file = scratch / 'result.json'
            args = argparse.Namespace(repo=str(repo), commit=sha, operation='checks', task=None, result=str(result_file),
                                      config=None, lock=[p.replace('<scratch>', str(scratch)) for p in lock_args],
                                      project=config['project'], require=str(require) if require else None)
            err = io.StringIO()
            env = {'XDG_STATE_HOME': str(scratch / 'state'), 'XDG_CONFIG_HOME': str(scratch / 'config'),
                   'DESKTOP_CI_LOCKS': '', 'BATCH_GATE_DESKTOP_LOCK': '',
                   **{key: value.replace('<scratch>', str(scratch)) for key, value in lock_env.items()}}
            taken = []

            def flock(lock, how):
                taken.append([str(lock.name).replace(str(scratch), '<scratch>'), how])

            with patch.dict(os.environ, env), patch.object(remote, 'tailscale', transport), \
                    patch.object(remote.fcntl, 'flock', flock), \
                    patch.object(protocol, 'validate_result', spy), contextlib.redirect_stderr(err):
                code = remote.run(args)
            request = seen['request']
            result = json.loads(result_file.read_text())
            out[name] = {'exit': code, 'request_keys': sorted(request), 'files': sorted(request['_files']),
                         'manifest_keys': sorted(request['manifest']),
                         'request_task_operation': [request['operation'], request['task']],
                         'required_in_request': request['required'], 'expected_keys': expected_seen,
                         'result_keys': sorted(result), 'result_metrics_keys': sorted(result['metrics']),
                         'locks_taken_in_order': taken, 'lock_flock_mode': 'LOCK_EX' if all(t[1] == remote.fcntl.LOCK_EX for t in taken) else 'other',
                         'lock_files_exist': sorted(str(p.relative_to(scratch)) for p in scratch.rglob('*.lock')),
                         'result_file_is_sorted_json_with_newline': result_file.read_text() == json.dumps(result, sort_keys=True) + '\n',
                         'stderr_lines': [re.sub(r'[0-9a-f]{8,}', '<hex>', line.replace(str(scratch), '<scratch>'))
                                          for line in err.getvalue().splitlines()]}
    return out


CONTROLLER_TOML = """
version = 1
project = "demo"
[toolchain.pins]
node = "24.19.0"
[[setup]]
name = "install"
run = ["pnpm", "install"]
network = true
[checks]
census = "preflight-history"
[[checks.phase]]
name = "lint"
task = "lint"
[[checks.phase]]
name = "typecheck"
task = "typecheck"
[[checks.phase]]
name = "test"
task = "test"
"""


def record_all():
    return {'verify': verify_corpus(), 'census': census_corpus(), 'config': config_corpus(),
            'controller': controller_corpus(), 'logs': logs_corpus()}


def record_from_base():
    """The record, refusing to run unless `desktop_ci/` is byte-identical to the base commit's."""
    base = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', BASE_REF], capture_output=True, text=True, check=True).stdout.strip()
    same = subprocess.run(['git', '-C', str(ROOT), 'diff', '--quiet', base, '--', 'desktop_ci'], check=False).returncode == 0
    if not same:
        raise SystemExit('refusing to record: desktop_ci/ differs from ' + BASE_REF + '; record goldens only from the base code')
    return {'_meta': {'recorded_from': base, 'what': 'tests/golden_harness.py run against desktop_ci/ identical to this commit'},
            **record_all()}


def logs_corpus():
    """`desktop-ci logs --job J --step S ...`: the command the controller sends the guest, its output and its exit codes.
    The guest program that formats the output (remote.LOGS) is pinned by its SHA-256, so its format cannot move."""
    import argparse
    from desktop_ci import remote

    job = '0123456789abcdef0123456789abcdef'
    out = {'guest_logs_program_sha256': hashlib.sha256(remote.LOGS.encode()).hexdigest()}
    cases = {'default': dict(step='application-checks'),
             'lines-task-match': dict(step='application-checks', lines=300, task='@x/db#test:db', match='FAIL|Error'),
             'preflight-step': dict(step='preflight-test', lines=50)}
    for name, options in cases.items():
        for status in (0, 255):
            sent = []

            def tailscale(host, command, data, timeout, on_line=None):
                sent.append(command)
                return status, ['line one', 'line two']

            args = argparse.Namespace(**{'job': job, 'lines': 120, 'task': None, 'match': '', **options})
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(remote, 'tailscale', tailscale), patch.object(remote, 'broker', lambda conf, command, timeout: command), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = remote.logs(args)
            out[f'{name}-transport-{status}'] = {'exit': code, 'stdout': stdout.getvalue(), 'stderr': stderr.getvalue(),
                                                 'command_tail': sent[0][-110:] if sent else None,
                                                 'command_prefix': sent[0][:40]}
    return out


BASE_REF = 'c59f0d9'


if __name__ == '__main__':
    print(json.dumps(record_from_base(), indent=1, sort_keys=True))
