"""A job's test evidence, read strictly: the phase history and Vitest JSON reports.

Runs as the project's unprivileged user (the worker passes this file as `-c`
code and validates the printed JSON again), because the files belong to the
job. Everything fails closed: a missing, symlinked, oversized, malformed or
inconsistent report is an error, never a skipped one, and the reports the
trusted required profile names must all be present. A red job may still report
whatever evidence it has; the caller decides what a green needs.

This reads evidence the job's own checks produced. It proves the census is
complete and self-consistent; it cannot prove the tests are honest, which
needs a commit that cannot run arbitrary code in its own tests.
"""
import itertools
import json
import os
import re
import stat
import sys

PHASES = ('lint', 'typecheck', 'test')
ROW_MODE = {'checks': 'fail_fast', 'warm': 'all'}
MAX_HISTORY_BYTES = 1 << 20
MAX_REPORT_BYTES = 50 << 20
MAX_REPORTS = 64
MAX_FAILED_TESTS = 50
# Turbo --summarize run summaries: <repo>/.turbo/runs/<id>.json, one per `turbo run`, written under the job's own
# checkout, which the next job's reset deletes. They are read here, at the end of the checks, before that.
SUMMARY_DIR = '.turbo/runs'
SUMMARY_NAME = re.compile(r'[A-Za-z0-9]{8,64}\.json')
MAX_SUMMARIES = 16
MAX_SCAN_ENTRIES = 1024  # directory entries looked at, however many files a job leaves there
MAX_SUMMARY_BYTES = 16 << 20  # one summary parsed; a real MindHive one is about 2 MB
MAX_SUMMARIES_BYTES = 48 << 20  # all of them together
MAX_TASKS_PER_SUMMARY = 512
MAX_HELD_TASKS = 1024  # distinct tasks kept while merging; the slowest survive a prune
MAX_TASK_TIMES = 128
MAX_TASK_TIMES_BYTES = 16384  # keeps the receipt well inside its size limit, whatever the task names
MAX_TASK_SECONDS = 2 * 60 * 60
TASK_ID = re.compile(r'[a-zA-Z0-9@_.:/#-]{1,160}')
CACHE_STATUSES = ('HIT', 'MISS')
REPORT_NAME = re.compile(r'[A-Za-z0-9@+._#:-]{1,200}\.json')
# The test tasks (`<pkg>#test`, `#test:db`, `//#test:scripts`, ...): the same pattern the cache promote uses, so the tasks
# a promote stores a report for are exactly the tasks a later hit can carry one for (a test pins them equal).
TEST_TASK = re.compile(r'[^#]*#test([:_-][a-z0-9:_-]*)?')
HASH = re.compile(r'[0-9a-f]{16}')
MAX_CARRIED = 64
PRINTABLE = re.compile(r'[^ -~]')
RUNS_ROOT = '/tmp/preflight-runs'
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
COUNTERS = (('numPassedTests', 'passed'), ('numFailedTests', 'failed'), ('numPendingTests', 'pending'),
            ('numTodoTests', 'todo'), ('numTotalTests', 'total'))


class CensusError(Exception):
    """The evidence is missing, unsafe or inconsistent."""


def printable(text, limit=300):
    text = PRINTABLE.sub(' ', str(text)).strip()
    return text[:limit] or '?'


def open_dir(path):
    """Open PATH one component at a time; a symlink anywhere is an error."""
    fd = os.open('/', DIR)
    try:
        for name in [p for p in path.split('/') if p]:
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError as error:
        os.close(fd)
        raise CensusError(f'cannot open {printable(path, 120)} safely ({type(error).__name__})') from error


def read_file(dir_fd, name, limit):
    try:
        # O_NONBLOCK: opening a FIFO for reading would otherwise wait for a writer, before fstat can refuse it.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as error:
        raise CensusError(f'cannot open {printable(name, 120)} ({type(error).__name__})') from error
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise CensusError(f'{printable(name, 120)} is not a regular file')
        if info.st_size > limit:
            raise CensusError(f'{printable(name, 120)} is larger than {limit} bytes')
        return handle.read(limit + 1)


def is_int(value):
    return type(value) is int


def task_time(task):
    """One Turbo summary task as {task, cache, seconds, exit_code}, or None when it has no usable timing."""
    if type(task) is not dict or type(task.get('taskId')) is not str or not TASK_ID.fullmatch(task['taskId']):
        return None
    cache, execution = task.get('cache'), task.get('execution')
    status = cache.get('status') if type(cache) is dict else None
    if status not in CACHE_STATUSES or type(execution) is not dict:
        return None
    start, end = execution.get('startTime'), execution.get('endTime')
    if not (is_int(start) and is_int(end) and 0 <= start <= end):
        return None
    seconds = (end - start + 500) // 1000
    if seconds > MAX_TASK_SECONDS:
        return None
    code = execution.get('exitCode')
    return {'task': task['taskId'], 'cache': status, 'seconds': seconds,
            'exit_code': code if is_int(code) and 0 <= code <= 255 else None}


def longer(entry, other):
    """Whether ENTRY took longer than OTHER, a real run (MISS) winning a tie against a cache replay."""
    return (entry['seconds'], entry['cache'] == 'MISS') > (other['seconds'], other['cache'] == 'MISS')


def no_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError('duplicate key')
    return dict(pairs)


def summary_names(fd):
    """The newest MAX_SUMMARIES summary file names among the first MAX_SCAN_ENTRIES directory entries."""
    names = []
    with os.scandir(fd) as entries:  # streamed: a directory of a million files is never listed whole
        for entry in itertools.islice(entries, MAX_SCAN_ENTRIES):
            if SUMMARY_NAME.fullmatch(entry.name):
                names.append(entry.name)
    return sorted(names)[-MAX_SUMMARIES:]  # Turbo run ids sort by time; keep the newest


def collect_task_times(repo):
    fd = open_dir(repo.rstrip('/') + '/' + SUMMARY_DIR)
    best, budget = {}, MAX_SUMMARIES_BYTES
    try:
        for name in summary_names(fd):
            try:
                raw = read_file(fd, name, min(MAX_SUMMARY_BYTES, budget))
                budget -= len(raw)
                summary = json.loads(raw, object_pairs_hook=no_duplicate_keys)
            except (CensusError, ValueError, RecursionError):
                continue  # this one file is unusable; the others still count
            tasks = summary.get('tasks') if type(summary) is dict else None
            for task in itertools.islice(tasks if type(tasks) is list else (), MAX_TASKS_PER_SUMMARY):
                entry = task_time(task)
                if entry and (entry['task'] not in best or longer(entry, best[entry['task']])):
                    best[entry['task']] = entry
            if len(best) > MAX_HELD_TASKS:
                best = {e['task']: e for e in sorted(best.values(), key=lambda e: (-e['seconds'], e['task']))[:MAX_TASK_TIMES]}
    finally:
        os.close(fd)
    kept, used = [], 0
    for entry in sorted(best.values(), key=lambda e: (-e['seconds'], e['task'])):
        used += len(json.dumps(entry, sort_keys=True)) + 2
        if len(kept) == MAX_TASK_TIMES or used > MAX_TASK_TIMES_BYTES:
            break
        kept.append(entry)
    return kept or None


def read_task_times(repo):
    """Per-task times from the job's Turbo run summaries: at most MAX_TASK_TIMES entries, slowest first, or None.

    This is measurement, not evidence, so nothing here can fail a job. No summary directory, or an unreadable,
    non-regular (a FIFO is refused without waiting), symlinked, oversized, duplicate-keyed, malformed or
    absurdly nested summary, or a task without a timing, is simply left out; and any other failure at all,
    MemoryError included, returns None, so the census never raises over this. Work is bounded: a fixed number
    of directory entries, bytes and tasks. A task that appears in more than one summary (a build run by the
    setup and again as a dependency of the tests) is listed once, as the run that took longest, which is the
    one that did the work rather than the cache replay. The job wrote these files, so each field is checked
    as the worker and the receipt will check it again."""
    try:
        return collect_task_times(repo)
    except Exception:  # noqa: BLE001  (optional telemetry must never fail the job, whatever went wrong)
        return None


def count(value, what):
    if type(value) is not int or value < 0:
        raise CensusError(f'{what} is missing or not a count')
    return value


def read_history(repo, commit, operation, green):
    fd = open_dir(repo)
    try:
        text = read_file(fd, '.preflight-history.jsonl', MAX_HISTORY_BYTES).decode('utf-8')
    except UnicodeDecodeError as error:
        raise CensusError('history is not UTF-8') from error
    finally:
        os.close(fd)
    try:
        rows = [json.loads(line) for line in text.splitlines()]
    except ValueError as error:
        raise CensusError('history is not JSON lines') from error
    if not all(type(row) is dict for row in rows):
        raise CensusError('history row is not an object')
    expected = len(PHASES) if green or operation == 'warm' else None
    if len(rows) > len(PHASES) or not rows or (expected and len(rows) != expected):
        raise CensusError('history has the wrong number of phase rows')
    return rows


def phase_metrics(rows, commit, operation):
    metrics = {'lint_s': None, 'typecheck_s': None, 'test_s': None, 'cache_hits': None, 'cache_misses': None}
    failed_tasks, failed_tests = [], []
    for row, phase in zip(rows, PHASES):
        if row.get('only') != phase or row.get('mode') != ROW_MODE[operation]:
            raise CensusError('history phase or mode mismatch')
        sha = row.get('sha')
        # Canonical history stores a short SHA; accept only a prefix of the exact commit.
        if type(sha) is not str or not re.fullmatch('[0-9a-f]{7,40}', sha) or not commit.startswith(sha):
            raise CensusError('history row is for another commit')
        if row.get('build_s') is not None:
            raise CensusError('history row includes a build')
        duration = row.get(phase + '_s')
        metrics[phase + '_s'] = duration if type(duration) is int and duration >= 0 else None
        for name in ('cache_hits', 'cache_misses'):
            if type(row.get(name)) is int:
                metrics[name] = (metrics[name] or 0) + row[name]
        for task in row.get('failed_tasks') or []:
            if task not in failed_tasks:
                failed_tasks.append(task)
        for test in row.get('failed_tests') or []:
            if len(failed_tests) < MAX_FAILED_TESTS:
                # name is null for a file-level failure such as an import error.
                failed_tests.append(printable(' :: '.join(str(test[k]) for k in ('task', 'file', 'name') if test.get(k))))
    return metrics, [printable(task, 160) for task in failed_tasks[:128]], failed_tests


# Vitest's JSON reporter writes one assertion record per test, and every counter is a tally of them:
# numPassedTests counts `passed`, numFailedTests `failed`, numPendingTests `skipped`, numTodoTests `todo`, and
# numTotalTests all of them. A `pending` record is a test that never finished. Real reports have shown it
# counted in the total but not in numPendingTests, and Vitest 4.1.5 also emits it for run/queued states that DO
# count in numPendingTests; a report like that fails the tally below. That is a deliberate fail-closed
# exception: a green job may not contain a `pending` record at all (judge_reports), whatever the counters say.
# Any other status is not understood, so it is an error.
STATUS_TALLY = {'passed': 'passed', 'failed': 'failed', 'skipped': 'pending', 'todo': 'todo', 'pending': 'unrun'}


def _normal(path):
    """os.path.normpath, but with any run of leading separators collapsed to one.

    POSIX normpath keeps exactly two leading slashes, yet Linux resolves '//a', '///a' and '/a' to one file.
    """
    path = os.path.normpath(path)
    return '/' + path.lstrip('/') if path.startswith('//') else path


def _relative(name, root):
    """NAME normalized with POSIX rules, made relative to ROOT when inside it, with no leading './' or '/'."""
    path = _normal(name) if name else ''
    if root and path.startswith(root + '/'):
        path = path[len(root) + 1:]
    return path.lstrip('/') if path != '.' else ''


def suite_paths(name, repo):
    """Every repo-relative path a suite name can mean, '/'-separated, with no leading './' or '/'.

    Vitest names suites by absolute path. A path inside REPO is made relative to it; one outside (or a
    relative name that climbs out) keeps its normalized text minus the leading slashes, so it can still be
    matched and is never silently exempt.

    Two forms, because a backslash is a legal Linux filename character but may also be a Windows separator:
    the RAW name normalized with POSIX rules (the path Linux actually resolves: `ledger/\\../a.ts` is a
    directory literally named `\\..` inside ledger/), and the name with backslashes read as '/'. The raw form
    is always first and always consulted, so no match depends on the backslash reading alone.
    """
    root = _normal(repo).rstrip('/')
    raw = _relative(str(name), root)
    forms = [raw]
    converted = _relative(str(name).replace('\\', '/'), root)
    if converted != raw:
        forms.append(converted)
    return forms


def suite_path(name, repo):
    """The backslash-as-separator form of suite_paths, kept for callers that want one path."""
    return suite_paths(name, repo)[-1]


def is_critical(critical, name, repo):
    """Whether the pattern selects a suite, by any reading of its name.

    Path forms let a profile name a critical directory (`(^|/)ledger/`, `(^|/)test/reconstruct/`). Basename
    forms keep the existing basename-anchored patterns, whose `^` and `[-_.]` boundaries mean nothing on a
    path with directories, working unchanged; one is the basename of the RAW name, exactly what the matcher
    used before paths existed. Every form is an OR, and the raw POSIX reading is always among them, so this
    can only ever add critical suites, never remove one the old matcher or Linux's own resolution selects.
    """
    if not critical:
        return False
    forms = suite_paths(name, repo)
    candidates = forms + [os.path.basename(form) for form in forms] + [os.path.basename(str(name))]
    return any(critical.search(candidate) for candidate in candidates)


def report_summary(raw, critical, repo=''):
    try:
        report = json.loads(raw)
    except ValueError as error:
        raise CensusError('report is not JSON') from error
    if type(report) is not dict or type(report.get('testResults')) is not list or type(report.get('success')) is not bool:
        raise CensusError('report lacks success or testResults')
    summary = {key: count(report.get(field), field) for field, key in COUNTERS}
    failed_suites = count(report.get('numFailedTestSuites'), 'numFailedTestSuites')
    summary['success'] = report['success']
    summary['critical_skipped'] = 0
    tally = {'passed': 0, 'failed': 0, 'pending': 0, 'todo': 0, 'unrun': 0}
    for suite in report['testResults']:
        if type(suite) is not dict or type(suite.get('assertionResults')) is not list:
            raise CensusError('report suite is malformed')
        if suite.get('status') not in ('passed', 'failed'):
            raise CensusError('report suite has no status')
        failed_suites += suite['status'] == 'failed'
        skipped_here = 0
        for assertion in suite['assertionResults']:
            kind = STATUS_TALLY.get(assertion.get('status')) if type(assertion) is dict else None
            if kind is None:
                raise CensusError('report has a malformed assertion record')
            tally[kind] += 1
            skipped_here += kind != 'passed' and kind != 'failed'
        if is_critical(critical, suite.get('name', ''), repo):
            summary['critical_skipped'] += skipped_here
    counted = {key: summary[key] for key in ('passed', 'failed', 'pending', 'todo')}
    if {key: tally[key] for key in counted} != counted or sum(tally.values()) != summary['total']:
        raise CensusError('report counters disagree with its assertion records')
    summary['failed_suites'] = failed_suites
    summary['unrun'] = tally['unrun']
    return summary


def read_reports(report_dir, profile, repo=''):
    critical = re.compile(profile['critical_suite_pattern']) if profile.get('critical_suite_pattern') else None
    fd = open_dir(report_dir)
    try:
        names = sorted(name for name in os.listdir(fd) if name.endswith('.json'))
        if len(names) > MAX_REPORTS:
            raise CensusError(f'more than {MAX_REPORTS} reports')
        reports = {}
        for name in names:
            if not REPORT_NAME.fullmatch(name):
                raise CensusError('report name is not allowed')
            reports[name] = report_summary(read_file(fd, name, MAX_REPORT_BYTES), critical, repo)
        return reports
    finally:
        os.close(fd)


def judge_reports(reports, profile, green, carry=False):
    """Raise unless a green job's reports are complete and clean.

    CARRY leaves out the two questions that need the whole picture, whether every required report is present at its
    floor and whether there are any reports at all: the caller asks them after adding the reports its cache hits carry.
    Every report that is here must still be green."""
    if not green:
        return
    if not carry:
        for name, minimum in profile['required_reports'].items():
            if name not in reports:
                raise CensusError('a required test report is missing: ' + printable(name, 120))
            if reports[name]['passed'] < minimum:
                raise CensusError('a required test report ran too few tests: ' + printable(name, 120))
        if not reports:
            raise CensusError('no test reports')
    for name, summary in reports.items():
        if not summary['success'] or summary['failed'] or summary['failed_suites']:
            raise CensusError('a test report is not green: ' + printable(name, 120))
        if summary['unrun']:
            raise CensusError('a test report has tests that never ran: ' + printable(name, 120))


def report_name(task_id):
    return task_id.replace('/', '+') + '.json'


def read_test_task_records(repo):
    """{task id: {'hashes': {hash}, 'remote': bool, 'executed': bool, 'bad': bool}} for every test task the job's Turbo
    summaries name. A summary that cannot be read safely is left out (it cannot make a hit); the directory missing
    is no records. REMOTE is a hit served by the store, EXECUTED a run in this job, BAD anything that cannot be believed:
    a hit with no usable hash or task id, a failure, an exit code that is not an integer."""
    records = {}
    try:
        fd = open_dir(repo.rstrip('/') + '/' + SUMMARY_DIR)
    except CensusError:
        return records
    budget = MAX_SUMMARIES_BYTES
    try:
        for name in summary_names(fd):
            try:
                raw = read_file(fd, name, min(MAX_SUMMARY_BYTES, budget))
                budget -= len(raw)
                summary = json.loads(raw, object_pairs_hook=no_duplicate_keys)
            except (CensusError, ValueError, RecursionError):
                continue
            tasks = summary.get('tasks') if type(summary) is dict else None
            for entry in itertools.islice(tasks if type(tasks) is list else (), MAX_TASKS_PER_SUMMARY):
                note_test_task(entry, records)
    finally:
        os.close(fd)
    return records


def note_test_task(entry, records):
    if type(entry) is not dict:
        return
    task_id = entry.get('taskId')
    if type(task_id) is not str or '#test' not in task_id:
        return  # not a test task (or not a task at all)
    cache, execution = entry.get('cache'), entry.get('execution')
    status = cache.get('status') if type(cache) is dict else None
    if status not in CACHE_STATUSES:
        return
    if not TASK_ID.fullmatch(task_id):
        if status == 'HIT':  # it may be a test task; a hit that cannot be named cannot be carried, so it is not skipped
            raise CensusError('a cached test task is inconsistent in the run summaries: ' + printable(task_id, 120))
        return
    if not TEST_TASK.fullmatch(task_id):
        return  # `#testing`, `#test-` prefixes aside, not a test task
    record = records.setdefault(task_id, {'hashes': set(), 'remote': False, 'executed': False, 'bad': False})
    if status == 'MISS':
        record['executed'] = True
        return
    code = execution.get('exitCode') if type(execution) is dict and 'exitCode' in execution else 0
    if is_int(code) is False or code != 0 or type(entry.get('hash')) is not str or not HASH.fullmatch(entry['hash']):
        record['bad'] = True
        return
    record['hashes'].add(entry['hash'])
    record['remote'] = record['remote'] or cache.get('source') == 'REMOTE'


def carried_hits(repo, reports):
    """The test tasks the cache served that have no report of the job's own, as [{task, hash}] sorted by task."""
    hits = []
    for task_id, record in sorted(read_test_task_records(repo).items()):
        if report_name(task_id) in reports or record['executed']:
            continue  # the job wrote its report (a run beats a replay) or ran it; never both
        if not record['hashes'] and not record['bad']:
            continue
        if record['bad'] or len(record['hashes']) != 1:
            raise CensusError('a cached test task is inconsistent in the run summaries: ' + printable(task_id, 120))
        if record['remote']:
            hits.append({'task': task_id, 'hash': next(iter(record['hashes']))})
    if len(hits) > MAX_CARRIED:
        raise CensusError(f'more than {MAX_CARRIED} carried test tasks')
    return hits


def collect(repo, commit, operation, green, profile, runs_root=RUNS_ROOT, carry=False):
    """The metrics, failed tasks and (with CARRY) the cache hits whose reports the job did not write.

    Returns (metrics, failed_tasks, hits) with CARRY, else (metrics, failed_tasks), exactly as before."""
    metrics, failed_tasks, hits = _collect(repo, commit, operation, green, profile, runs_root, carry)
    return (metrics, failed_tasks, hits) if carry else (metrics, failed_tasks)


def _collect(repo, commit, operation, green, profile, runs_root, carry):
    rows = read_history(repo, commit, operation, green)
    metrics, failed_tasks, failed_tests = phase_metrics(rows, commit, operation)
    task_times = read_task_times(repo)
    if task_times is not None:  # optional: a receipt without it stays valid
        metrics['task_times'] = task_times
    metrics.update({'tests_passed': None, 'tests_failed': None, 'tests_pending': None, 'critical_skipped': None,
                    'reports': None, 'report_counts': None, 'failed_tests': failed_tests})
    log_dir = rows[2].get('log_dir') if len(rows) == len(PHASES) else None
    if not log_dir:
        if green:
            raise CensusError('the test phase recorded no log directory')
        return metrics, failed_tasks, []
    if type(log_dir) is not str or not os.path.normpath(log_dir).startswith(runs_root + '/'):
        raise CensusError('the test log directory is outside the runs root')
    reports = read_reports(os.path.normpath(log_dir) + '/vitest', profile, repo)
    judge_reports(reports, profile, green, carry)
    hits = carried_hits(repo, reports) if carry and green else []
    metrics.update({'tests_passed': sum(r['passed'] for r in reports.values()),
                    'tests_failed': sum(r['failed'] for r in reports.values()),
                    'tests_pending': sum(r['pending'] for r in reports.values()),
                    'critical_skipped': sum(r['critical_skipped'] for r in reports.values()),
                    'reports': len(reports),
                    'report_counts': {name: r['passed'] for name, r in reports.items()}})
    return metrics, failed_tasks, hits


def main(argv):
    request = json.loads(argv[0])
    try:
        carry = 'carry' in request  # present only when the worker wants the cache hits named; it must then be true
        if carry and request['carry'] is not True:
            raise CensusError('carry must be true when present')
        answer = collect(request['repo'], request['commit'], request['operation'],
                         request['green'], request['profile'], request['runs_root'], carry=carry)
        out = {'metrics': answer[0], 'failed_tasks': answer[1]}
        if carry:
            out['carry'] = {'hits': answer[2]}
        print(json.dumps(out, sort_keys=True))
    except CensusError as error:
        print(json.dumps({'error': printable(error, 200)}))
        raise SystemExit(1)


if __name__ == '__main__':
    main(sys.argv[1:])
