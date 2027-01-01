"""The tests of a finished job, one row each: file, name, result and time. For measurement only, never a verdict.

`recording.py` runs this after the job's result is stored, as the project's unprivileged account, with this text as
`-c` code and census.py's text on stdin (for its safe file reading). It prints one line. The job wrote the reports, so
nothing here is trusted: a report that can't be read is counted and left out, and the controller checks every field.
"""
import base64
import itertools
import json
import os
import resource
import sys
import types
import zlib

MAX_REPORT_BYTES = 32 << 20
MAX_ALL_BYTES = 96 << 20
RESULTS = {'passed': 'passed', 'failed': 'failed', 'skipped': 'skipped', 'todo': 'skipped', 'pending': 'not_run'}


def names_in(census, fd):
    """The first names in a folder: it is never listed whole, however many files a job left there."""
    with os.scandir(fd) as entries:
        return [entry.name for entry in itertools.islice(entries, census.MAX_SCAN_ENTRIES)]


def checkout(census, home):
    """The one checkout in the project's folder: every job starts by emptying it."""
    fd = census.open_dir(home + '/profiles')
    try:
        names = names_in(census, fd)
    finally:
        os.close(fd)
    if len(names) != 1:
        raise census.CensusError('not exactly one checkout')
    return f'{home}/profiles/{names[0]}/work/repo'


def history(census, repo, commit):
    """The rows its checks wrote for COMMIT."""
    fd = census.open_dir(repo)
    try:
        text = census.read_file(fd, '.preflight-history.jsonl', census.MAX_HISTORY_BYTES).decode('utf-8', 'replace')
    finally:
        os.close(fd)
    rows = [json.loads(line) for line in text.splitlines()]
    if not all(commit.startswith(row['sha']) and len(row['sha']) >= 7 for row in rows):
        raise census.CensusError('the history is for another commit')
    return rows


def steps_of(rows):
    """[name, ms] of each step a row names in its optional `steps` object."""
    named = (row.get('steps') for row in rows)
    return [[name, took] for steps in named if type(steps) is dict for name, took in steps.items()]


def log_dir_of(census, rows):
    """The log folder of the job's test phase."""
    path = os.path.normpath(next(row['log_dir'] for row in reversed(rows) if type(row.get('log_dir')) is str))
    if not path.startswith(census.RUNS_ROOT + '/'):
        raise census.CensusError('the test log directory is outside the runs root')
    return path


def file_row(census, suite, repo):
    tests = []
    for one in suite['assertionResults']:
        # Joined as Vitest's own reporters do it. `fullName` has spaces there, which hides where a name starts.
        name = ' > '.join([*map(str, one.get('ancestorTitles') or []), str(one.get('title'))])
        tests.append([name, RESULTS[one['status']], one.get('duration')])
    start, end = suite.get('startTime'), suite.get('endTime')
    timed = all(type(at) in (int, float) for at in (start, end)) and 0 < start <= end
    ran = not tests or any(result == 'passed' for _, result, _ in tests)
    return {'file': census.suite_paths(suite.get('name', ''), repo)[0],
            'result': 'failed' if suite.get('status') == 'failed' else 'passed' if ran else 'skipped',
            'duration_ms': end - start if timed else None, 'tests': tests}


def collect(census, home, commit):
    """{'reports': [{task, duration_ms, success, files}], 'steps': [[name, ms]], 'unread': how many reports were left out}"""
    repo = checkout(census, home)
    rows = history(census, repo, commit)
    fd = census.open_dir(home + log_dir_of(census, rows) + '/vitest')  # the job's /tmp is the project's tmp
    reports, unread, budget = [], 0, MAX_ALL_BYTES
    try:
        for name in sorted(name for name in names_in(census, fd) if census.REPORT_NAME.fullmatch(name))[:census.MAX_REPORTS]:
            try:
                raw = census.read_file(fd, name, min(MAX_REPORT_BYTES, budget))
                budget -= len(raw)
                report = json.loads(raw)
                files = [file_row(census, suite, repo) for suite in report['testResults']]
                ends = [suite['endTime'] for suite in report['testResults'] if type(suite.get('endTime')) in (int, float)]
                took = max(ends) - report['startTime'] if ends else None
                reports.append({'task': name[:-len('.json')].replace('+', '/'), 'success': report['success'] is True,
                                'duration_ms': took, 'files': files})
            except (census.CensusError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                unread += 1
    finally:
        os.close(fd)
    return {'reports': reports, 'steps': steps_of(rows), 'unread': unread}


def main(argv):
    resource.setrlimit(resource.RLIMIT_AS, (3 << 30, 3 << 30))
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    census = types.ModuleType('census')
    exec(compile(sys.stdin.read(), 'census.py', 'exec'), census.__dict__)
    request = json.loads(argv[0])
    rows = json.dumps(collect(census, request['home'], request['commit']), separators=(',', ':')).encode()
    print('CI_DESKTOP_TESTS: ' + base64.b64encode(zlib.compress(rows)).decode('ascii'))


if __name__ == '__main__':
    main(sys.argv[1:])
