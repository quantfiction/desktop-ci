"""Keeps a finished job's numbers for a run log on this machine: its steps, its tasks, and every test with its time.

Off unless the user config names a folder: `record_runs = "/path"` in ~/.config/desktop-ci/config.toml. Then each job
with a valid result leaves one folder there, `desktop-<job id>`, which appears complete or not at all:

    run.json       the job: project, commit, result, times, and its steps (kind `phase`), Turbo tasks (kind `task`)
                   and what the checks say of their own steps (kind `step`)
    tests-N.json   one per test report: its files and their tests

It is measurement, not evidence. It runs after the result is validated and written, it is given a copy, and whatever goes
wrong here is one line on stderr: no result, receipt or exit code depends on it. The reports are read through a second,
read-only command on the guest, so the job and its pinned code are the same with and without it.
"""
from __future__ import annotations

import base64
import contextlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import time
import zlib

from . import remote

GUEST = Path(__file__).resolve().parent / 'guest'
FETCH_SECONDS = 30  # a gate waits for this; a few seconds is normal
CHECK_SECONDS = 20  # the names are the job's own text, and matching them must not take for ever either
MAX_LINE = 8 << 20
MAX_ROWS = 16 << 20  # unpacked; parsing it can take 20 times as much memory. A MindHive job is about 3 MB
MAX_REPORTS, MAX_FILES, MAX_TESTS, MAX_STEPS = 64, 10_000, 100_000, 64
MAX_MS = 4 * 60 * 60 * 1000
RESULTS = ('passed', 'failed', 'skipped', 'not_run')
JOB_ID = re.compile('[0-9a-f]{32}')

# Names are the only free text that is kept, so a secret in one is taken out.
SECRETS = (
    (re.compile(r'([a-z][a-z0-9+.-]*://)[^\s/]+@', re.I), r'\1***@'),
    (re.compile(r'''\b(authorization\s*[=:]\s*["']?)(?:[a-z]+\s+)?[^\s"',;]+''', re.I), r'\1***'),
    (re.compile(r'\b(?:sk|pk|rk)[_-](?:live|test|ant|proj)[\w-]{6,}|\bAKIA[A-Z0-9]{12,}|\bxox[a-z]-[\w-]{6,}|\bgh[a-z]_\w{12,}'
                r'|\bgithub_pat_\w{12,}|\bsk-[\w-]{16,}|\bAIza[\w-]{20,}|\btskey-[\w-]{8,}'), '***'),
    (re.compile(r'''\b([\w-]{0,40}?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|credentials?))(["']?\s*[=:]\s*)'''
                r'''("[^"]*"|'[^']*'|[^\s"'&;]+)''', re.I), r'\1\2***'),
    (re.compile(r'''\b(bearer)\s+[^\s"',;]{4,}''', re.I), r'\1 ***'),
)

# Runs as root on the guest (sudo), only to become the project's account: that account reads its own reports, with no
# network, and root passes on a bounded amount of what it prints without looking at it. It takes no lock, so it can never
# make a job fail: a job that starts meanwhile ends it. Stdin: {"project", "job", "code", "census"}.
FETCH = r'''
import json,os,pwd,re,signal,subprocess,sys
from pathlib import Path
os.umask(0o077)
request=json.loads(sys.stdin.read(1024*1024));project=request['project'];job=request['job']
assert re.fullmatch('[a-z][a-z0-9]*(-[a-z0-9]+)*',project) and len(project)<=28 and re.fullmatch('[0-9a-f]{32}',job)
for name in ('code','census'):assert isinstance(request[name],str) and len(request[name])<=200000
result=json.loads((Path('/var/lib/mindhive-ci-validation')/job/'result.json').read_text())
assert result['job_id']==job and result['project']==project
account=pwd.getpwnam('ci-'+project);assert account.pw_uid!=0 and account.pw_gid!=0
where=json.dumps({'home':'/var/lib/desktop-ci/projects/'+project,'commit':result['commit']})
def late(*_):raise SystemExit(1)
signal.signal(signal.SIGALRM,late);signal.alarm(SECONDS)
child=subprocess.Popen(['/usr/bin/unshare','--net','/usr/bin/setpriv','--reuid',str(account.pw_uid),'--regid',str(account.pw_gid),
 '--clear-groups','--no-new-privs','--bounding-set=-all','/usr/bin/python3','-I','-B','-c',request['code'],where],
 stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'},cwd='/',start_new_session=True)
try:
 child.stdin.write(request['census'].encode());child.stdin.close()
 out=child.stdout.read(LIMIT+1)
finally:
 child.kill();child.wait()
assert len(out)<=LIMIT
sys.stdout.write(out.decode('ascii'))
'''


def say(message: str) -> None:
    print(f'[desktop] {message}', file=sys.stderr, flush=True)


def text(value, limit: int = 500) -> str:
    """One printable line, without secrets."""
    if type(value) is not str or not value:
        raise ValueError('a name is missing')
    line = ''.join(c if c.isprintable() else ' ' for c in value[:2 * limit])
    for pattern, instead in SECRETS:
        line = pattern.sub(instead, line)
    return line[:limit]


def millis(value) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_MS:
        raise ValueError('a time is out of range')
    return round(value, 1)


def outcome(value) -> str:
    if value not in RESULTS:
        raise ValueError('an unknown result')
    return value


def parse_rows(lines: list[str], selection: str) -> tuple[list[dict], list[dict], int]:
    """The guest's answer in the run log's own form, checked field by field: test reports, steps, reports it couldn't read."""
    found = [line.split(': ', 1)[1] for line in lines if line.startswith('CI_DESKTOP_TESTS: ')]
    if len(found) != 1 or len(found[0]) > MAX_LINE:
        raise ValueError('no single answer')
    unpack = zlib.decompressobj()
    raw = unpack.decompress(base64.b64decode(found[0], validate=True), MAX_ROWS)
    if not unpack.eof:
        raise ValueError('the answer is cut off or too large')
    answer = json.loads(raw)
    if len(answer['reports']) > MAX_REPORTS or type(answer['unread']) is not int:
        raise ValueError('too many reports')
    reports, files, tests = [], 0, 0
    until = time.monotonic() + CHECK_SECONDS

    def in_time() -> None:  # before every name that is matched: a file's and a report's too, not only a test's
        if time.monotonic() > until:
            raise ValueError('checking the answer took too long')

    for report in answer['reports']:
        in_time()
        rows = []
        for one in report['files']:
            in_time()
            files, tests = files + 1, tests + len(one['tests'])
            if files > MAX_FILES or tests > MAX_TESTS:
                raise ValueError('too many tests')
            checked = []
            for name, result, took in one['tests']:
                in_time()
                checked.append({'name': text(name), 'result': outcome(result), 'duration_ms': millis(took)})
            rows.append({'file': text(one['file']), 'project': None, 'result': outcome(one['result']),
                         'duration_ms': millis(one['duration_ms']),
                         'tests': checked})
        reports.append({'v': 1, 'runner': 'vitest', 'lane': text(report['task'], 200), 'selection': selection,
                        'duration_ms': round(millis(report['duration_ms']) or 0),
                        'result': 'passed' if report['success'] is True else 'failed', 'files': rows})
    steps = []
    for name, took in answer['steps'][:MAX_STEPS]:
        in_time()
        with contextlib.suppress(ValueError, TypeError):  # a step that makes no sense is left out; the tests are still worth keeping
            steps.append({'kind': 'step', 'name': text(name, 100), 'duration_ms': round(millis(took)), 'result': 'unknown'})
    return reports, steps, answer['unread']


def fetch_tests(conf: dict, result: dict) -> tuple[list[dict], list[dict], int]:
    script = FETCH.replace('LIMIT', str(MAX_LINE)).replace('SECONDS', str(FETCH_SECONDS - 8))
    request = {'project': result['project'], 'job': result['job_id'], 'code': (GUEST / 'test_rows.py').read_text(),
               'census': (GUEST / 'census.py').read_text()}
    command = remote.broker(conf, 'sudo /usr/bin/python3 -B -c ' + shlex.quote(script), FETCH_SECONDS)
    status, lines = remote.tailscale(conf['host'], command, json.dumps(request), FETCH_SECONDS)
    if status != 0:
        raise ValueError(f'transport exit {status}')
    return parse_rows(lines, selection_of(result))


def selection_of(result: dict) -> str:
    """`affected` if the cache stood in for some tests: the job then ran only what the change could affect.

    Only a green job names what it carried. For a red one the task times show it."""
    reused = any('#test' in task['task'] and task['cache'] == 'HIT' for task in result['metrics'].get('task_times') or [])
    return 'affected' if result.get('carried') or reused else 'every'


def ended_as(code) -> str:
    return 'unknown' if code is None else 'passed' if code == 0 else 'failed'


def run_row(result: dict, ended: float, own_steps: list[dict]) -> dict:
    code = result['exit_code']
    steps = [{'kind': 'phase', 'name': step['name'], 'duration_ms': step['duration_ms'],
              'result': ended_as(step['exit_code'])} for step in result['steps']]
    steps += [{'kind': 'task', 'name': task['task'], 'duration_ms': task['seconds'] * 1000, 'cache': task['cache'],
               'result': ended_as(task['exit_code'])} for task in result['metrics'].get('task_times') or []]
    # What the checks' own phases took, which the job has in whole seconds; `own_steps` is finer, where a project names any.
    steps += [{'kind': 'step', 'name': 'checks: ' + phase, 'duration_ms': result['metrics'][phase + '_s'] * 1000, 'result': 'unknown'}
              for phase in ('lint', 'typecheck', 'test') if result['metrics'].get(phase + '_s') is not None]
    steps += own_steps
    return {'v': 1, 'id': 'desktop:' + result['job_id'], 'name': result['operation'], 'kind': 'gate', 'machine': 'desktop',
            'project': result['project'], 'commit': result['commit'], 'code': result['commit'], 'dirty': False,
            'started_ms': round(ended * 1000) - result['duration_ms'], 'duration_ms': result['duration_ms'],
            'exit_code': code, 'steps': steps,
            # Carried reports count here; the rows in tests-N.json are only the tests this job ran.
            'tests_passed': result['metrics']['tests_passed'], 'tests_failed': result['metrics']['tests_failed'],
            # 124 is the worker's own time limit; above 128 or below 0 something was killed.
            'result': 'passed' if code == 0 else 'interrupted' if code == 124 or code > 128 or code < 0 else 'failed'}


def write(folder: Path, name: str, value: dict) -> None:
    with open(folder / name, 'x', encoding='utf-8', opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
        json.dump(value, out, ensure_ascii=False)


def save(conf: dict, result: dict | None) -> None:
    """Record one job from its validated RESULT. Never raises, and returns nothing to act on."""
    partial = None
    try:
        target = remote.user_config().get('record_runs')
        if target is None or result is None:
            return
        ended = time.time()
        if type(target) is not str or not os.path.isabs(target) or not JOB_ID.fullmatch(result['job_id']):
            raise ValueError('record_runs must be an absolute path')
        name = 'desktop-' + result['job_id']
        partial = Path(target) / ('.' + name)  # a name that starts with a dot is still being written
        reports: list[dict] = []
        steps: list[dict] = []
        note = ''
        if result['operation'] != 'bisect':
            try:
                reports, steps, unread = fetch_tests(conf, result)
                note = f' ({unread} reports unreadable)' if unread else ''
            except Exception as error:  # noqa: BLE001  (the job itself is still worth a row)
                note = f' (without its tests: {type(error).__name__})'
        partial.mkdir(mode=0o700)
        write(partial, 'run.json', run_row(result, ended, steps))
        for number, report in enumerate(reports, 1):
            write(partial, f'tests-{number}.json', report)
        os.rename(partial, Path(target) / name)
        count = sum(len(file['tests']) for report in reports for file in report['files'])
        say(f'job {result["job_id"][:8]}: recorded with {count} tests{note}')
    except BaseException as error:  # noqa: BLE001  (a bad user config is a SystemExit; Ctrl-C here only ends the recording)
        if partial is not None:
            shutil.rmtree(partial, ignore_errors=True)
        say(f'this job is not in the run log ({type(error).__name__})')
