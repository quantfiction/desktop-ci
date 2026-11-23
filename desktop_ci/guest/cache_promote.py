"""Promote a green job's Turbo entries into the project's cache store, and keep that store bounded.

Five modes, each run by the worker as an unprivileged account with `python3 -B -c <this file> MODE JSON`:

    reader  as the PROJECT account (`ci-<p>`), which owns the job's checkout and Turbo directory. It lists the entries
            that may be promoted and writes them to stdout as one framed stream. It has no access to the store.
    writer  as the CACHE account (`cc-<p>`, empty network namespace). It reads that stream on stdin, validates
            every name, size and body, and installs the entries below the store. It is given no job path.
    evict   as the cache account: drop entries not hit for MAX_AGE_DAYS, then the oldest until the store fits its cap.
    wipe    as the cache account: empty `turbo` and `evidence` (`desktop-ci cache wipe`).
    restore as the cache account: read the stored evidence (a green Vitest report and where it came from) of the test
            tasks a job was served from the cache, check it, and print it as one JSON document. It never writes.

Every entry has evidence: a test task's is its green report (schema 1), any other task's a note (schema 2, no report).
The read-only cache server serves an archive only when its evidence is there, so an entry proves itself or is a miss.

What may be promoted. Only a hash that this job's own Turbo run summaries (`.turbo/runs/*.json`) show as EXECUTED
(`cache.status` MISS) with exit code 0, in no summary as a failure, and with one task id. A replayed HIT, a failed,
cancelled or unknown task, and a file the summaries do not name are never promoted, whatever is on disk. A test task
(`<pkg>#test`, `#test:db`, ...) also needs its Vitest report to be a green report: `<task id, "/" as "+">.json` in the
`vitest` directory of the test phase's log directory. Without it neither the report nor the entry is promoted, because a
later cache hit must be able to show its test evidence. A job that is not green promotes nothing: the reader is told
`green` and prints an empty stream otherwise, and the worker does not call it.

Every read is `O_NOFOLLOW|O_NONBLOCK` below a directory descriptor and must be a regular file under a size cap
(a FIFO is refused without waiting, a symlink without following it); scans and byte totals are bounded; the writer
installs evidence, then meta, then the archive, each by rename, so an archive is only ever visible with everything it
needs, and keeps an entry that is already there. The job is not trusted: it wrote the summaries and the files. What
this cannot establish is that a hash is truthful, only that what is installed is what the job executed and passed.
"""
import itertools
import json
import os
import re
import stat
import sys
import time

HASH = re.compile(r'[0-9a-f]{16}')
PROFILE = HASH
ENTRY_NAME = re.compile(r'[0-9a-f]{16}(\.tar\.zst|-meta\.json)')
TASK_ID = re.compile(r'[a-zA-Z0-9@_.:/#-]{1,160}')
TEST_TASK = re.compile(r'[^#]*#test([:_-][a-z0-9:_-]*)?')
REPORT_NAME = re.compile(r'[A-Za-z0-9@+._#:-]{1,200}\.json')
SUMMARY_NAME = re.compile(r'[A-Za-z0-9]{8,64}\.json')
JOB_ID = re.compile(r'[0-9a-f]{32}')
GIT_ID = re.compile(r'[0-9a-f]{40}')
TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
ARCHIVE, META = '.tar.zst', '-meta.json'
ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'
MAGIC_LINE = b'DCI-PROMOTE 1\n'
SCHEMA = 1  # the evidence of a test task: its report
SCHEMA_OTHER = 2  # the evidence of any other task: a note, no report

MAX_ARCHIVE = 256 << 20
MAX_META = 4096
MAX_REPORT = 8 << 20
MAX_EVIDENCE = MAX_REPORT + 8192  # an evidence file: a report in an envelope
MAX_WANTED = 64  # test tasks one restore asks for (the most a result can carry)
MAX_RESTORE = 96 << 20  # bytes of report one restore hands back
MAX_ENTRIES = 512  # entries one job may promote
MAX_STREAM = 1 << 30  # bytes one job may promote
MAX_HEADER = 1024
MAX_SUMMARIES = 16
MAX_SCAN_ENTRIES = 1024
MAX_SUMMARY_BYTES = 16 << 20
MAX_SUMMARIES_BYTES = 48 << 20
MAX_TASKS_PER_SUMMARY = 2048
MAX_HISTORY_BYTES = 1 << 20
MAX_STORE_FILES = 200_000  # files one eviction or size scan looks at
MAX_PROFILES = 64
MAX_WIPE_DEPTH = 8
DEFAULT_MAX_BYTES = 10 * 10**9
DEFAULT_MAX_AGE_DAYS = 14
STALE_TEMP_SECONDS = 3600
CHUNK = 1 << 20
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
PRINTABLE = re.compile(r'[^ -~]')


class PromoteError(Exception):
    """Something is missing, unsafe or malformed; the message is safe to show."""


class StreamBroken(PromoteError):
    """The output stream itself can no longer be trusted (a file changed while it was being copied): stop writing it."""


def printable(text, limit=200):
    text = PRINTABLE.sub(' ', str(text)).strip()
    return text[:limit] or '?'


def no_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError('duplicate key')
    return dict(pairs)


# ---- safe file access (the census's rules: no symlink, no FIFO, bounded) ------------------------------------

def open_dir(path):
    """Open the absolute PATH one component at a time; a symlink anywhere is an error."""
    if not path.startswith('/'):
        raise PromoteError('a directory path must be absolute')
    fd = os.open('/', DIR)
    try:
        for name in [part for part in path.split('/') if part]:
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError as error:
        os.close(fd)
        raise PromoteError(f'cannot open {printable(path, 120)} safely ({type(error).__name__})') from error


def open_regular(directory, name, limit):
    """(fd, size) of a regular file below DIRECTORY that is no larger than LIMIT. The caller closes fd."""
    try:
        fd = os.open(name, FILE, dir_fd=directory)  # O_NONBLOCK: a FIFO would wait for a writer before fstat can refuse it
    except OSError as error:
        raise PromoteError(f'cannot open {printable(name, 120)} ({type(error).__name__})') from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PromoteError(f'{printable(name, 120)} is not a regular file')
        if info.st_size > limit:
            raise PromoteError(f'{printable(name, 120)} is larger than {limit} bytes')
        return fd, info.st_size
    except BaseException:
        os.close(fd)
        raise


def read_file(directory, name, limit):
    fd, _ = open_regular(directory, name, limit)
    with os.fdopen(fd, 'rb') as handle:
        return handle.read(limit + 1)


# ---- reader: which entries of this job may be promoted -------------------------------------------------------

def is_int(value):
    return type(value) is int


def summary_names(fd):
    names = []
    with os.scandir(fd) as entries:  # streamed: a directory of a million files is never listed whole
        for entry in itertools.islice(entries, MAX_SCAN_ENTRIES):
            if SUMMARY_NAME.fullmatch(entry.name):
                names.append(entry.name)
    return sorted(names)[-MAX_SUMMARIES:]


def executed_entries(repo):
    """{hash: task id} for every task this job's Turbo summaries show as executed with exit 0 and never failing."""
    good, bad = {}, set()
    fd = open_dir(repo.rstrip('/') + '/.turbo/runs')
    budget = MAX_SUMMARIES_BYTES
    try:
        for name in summary_names(fd):
            try:
                raw = read_file(fd, name, min(MAX_SUMMARY_BYTES, budget))
                budget -= len(raw)
                summary = json.loads(raw, object_pairs_hook=no_duplicate_keys)
            except (PromoteError, ValueError, RecursionError):
                continue  # one unusable summary: the tasks only it names are simply not promoted
            tasks = summary.get('tasks') if type(summary) is dict else None
            for task in itertools.islice(tasks if type(tasks) is list else (), MAX_TASKS_PER_SUMMARY):
                classify(task, good, bad)
    finally:
        os.close(fd)
    return {name: task for name, task in good.items() if name not in bad}


def classify(task, good, bad):
    """Add one summary task to GOOD ({hash: task id}) or BAD (a set of hashes that must never be promoted)."""
    if type(task) is not dict or type(task.get('hash')) is not str or not HASH.fullmatch(task['hash']):
        return
    name, task_id = task['hash'], task.get('taskId')
    if type(task_id) is not str or not TASK_ID.fullmatch(task_id):
        bad.add(name)
        return
    cache, execution = task.get('cache'), task.get('execution')
    status = cache.get('status') if type(cache) is dict else None
    if status == 'HIT':
        return  # a replay: nothing ran, nothing to promote, and not evidence of a failure either
    code = execution.get('exitCode') if type(execution) is dict else None
    if status != 'MISS' or not is_int(code) or code != 0 or good.get(name, task_id) != task_id:
        bad.add(name)
        return
    good[name] = task_id


def vitest_directory(repo, runs_root):
    """The test phase's `vitest` report directory, from the job's preflight history, or None."""
    fd = open_dir(repo)
    try:
        text = read_file(fd, '.preflight-history.jsonl', MAX_HISTORY_BYTES).decode('utf-8')
        rows = [json.loads(line) for line in text.splitlines()]
    except (PromoteError, UnicodeDecodeError, ValueError):
        return None
    finally:
        os.close(fd)
    for row in reversed(rows):  # the newest test row: the one this job's checks wrote last
        log_dir = row.get('log_dir') if type(row) is dict and row.get('only') == 'test' else None
        if type(log_dir) is str:
            path = os.path.normpath(log_dir)
            if path.startswith(runs_root.rstrip('/') + '/'):
                return path + '/vitest'
    return None


def report_ok(report):
    """Whether a parsed Vitest JSON report is a green one: the checks every report of a green job already passed."""
    if type(report) is not dict or report.get('success') is not True or type(report.get('testResults')) is not list:
        return False
    for key in ('numPassedTests', 'numFailedTests', 'numFailedTestSuites', 'numTotalTests'):
        if not is_int(report.get(key)) or report[key] < 0:
            return False
    if report['numFailedTests'] or report['numFailedTestSuites']:
        return False
    for suite in report['testResults']:
        if type(suite) is not dict or suite.get('status') != 'passed' or type(suite.get('assertionResults')) is not list:
            return False
        for assertion in suite['assertionResults']:
            if type(assertion) is not dict or assertion.get('status') not in ('passed', 'skipped', 'todo'):
                return False
    return True


def report_name(task_id):
    name = task_id.replace('/', '+') + '.json'
    return name if REPORT_NAME.fullmatch(name) else None


def frame(out, header, body_fd=None, size=0, body=b''):
    out.write(json.dumps(header, sort_keys=True).encode() + b'\n')
    if body_fd is None:
        out.write(body)
        return
    sent = 0
    while sent < size:
        block = os.read(body_fd, min(CHUNK, size - sent))
        if not block:
            raise StreamBroken('a file shrank while it was being read')
        out.write(block)
        sent += len(block)
    if os.read(body_fd, 1):
        raise StreamBroken('a file grew while it was being read')


def reader(spec, out):
    """Write the promotable entries of a green job to OUT; returns {'candidates', 'emitted', 'skipped'} for the log."""
    repo, cache_dir, runs_root = spec['repo'], spec['job_cache'], spec['runs_root']
    skipped = {}

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    out.write(MAGIC_LINE)
    candidates = {}
    if spec['green'] is True:
        try:
            candidates = executed_entries(repo)
        except PromoteError:
            skip('no Turbo run summaries')
    emitted, total = 0, 0
    vitest = vitest_dir = None
    directory = None
    try:
        if candidates:
            directory = open_dir(cache_dir)
        for name, task in sorted(candidates.items())[:MAX_ENTRIES]:
            files = []
            try:
                report = None
                test = bool(TEST_TASK.fullmatch(task))
                if test:
                    if vitest_dir is None:
                        vitest_dir = vitest_directory(repo, runs_root) or False
                        vitest = open_dir(vitest_dir) if vitest_dir else None
                    if vitest is None or report_name(task) is None:
                        skip('test task without a report directory')
                        continue
                    raw = read_file(vitest, report_name(task), MAX_REPORT)
                    if len(raw) > MAX_REPORT:
                        raise PromoteError('report too large')
                    try:
                        parsed = json.loads(raw)
                    except (ValueError, RecursionError):
                        parsed = None
                    if not report_ok(parsed):
                        raise PromoteError('report is not green')
                    report = raw
                meta_fd, meta_size = open_regular(directory, name + META, MAX_META)
                files.append(meta_fd)
                archive_fd, archive_size = open_regular(directory, name + ARCHIVE, MAX_ARCHIVE)
                files.append(archive_fd)
                if os.pread(archive_fd, 4, 0) != ZSTD_MAGIC:
                    raise PromoteError('archive is not zstd')
                if total + archive_size + meta_size + len(report or b'') > MAX_STREAM:
                    skip('stream budget')
                    continue
                if report is not None:
                    frame(out, {'kind': 'report', 'hash': name, 'task': task, 'size': len(report)}, body=report)
                frame(out, {'kind': 'meta', 'hash': name, 'size': meta_size}, meta_fd, meta_size)
                frame(out, {'kind': 'archive', 'hash': name, 'task': task, 'test': test, 'size': archive_size},
                      archive_fd, archive_size)
                total += archive_size + meta_size + len(report or b'')
                emitted += 1
            except StreamBroken:
                raise
            except PromoteError as error:
                skip(printable(error, 60))
            finally:
                for fd in files:
                    os.close(fd)
    finally:
        for fd in (directory, vitest):
            if fd is not None:
                os.close(fd)
    out.write(json.dumps({'kind': 'end'}).encode() + b'\n')
    return {'candidates': len(candidates), 'emitted': emitted, 'skipped': skipped}


# ---- writer: validate the stream and install -------------------------------------------------------------

def check_origin(origin):
    if (type(origin) is not dict or set(origin) != {'job_id', 'commit', 'tree', 'finished_at'}
            or not all(type(value) is str for value in origin.values())
            or not JOB_ID.fullmatch(origin['job_id']) or not GIT_ID.fullmatch(origin['commit'])
            or not GIT_ID.fullmatch(origin['tree']) or not TIMESTAMP.fullmatch(origin['finished_at'])):
        raise PromoteError('the provenance is invalid')
    return origin


def make_dir(parent, name):
    """The directory NAME below PARENT (created, mode 0700, if it is missing); a symlink or a file there is an error."""
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    try:
        return os.open(name, DIR, dir_fd=parent)
    except OSError as error:
        raise PromoteError(f'{printable(name, 60)} is not a directory the cache owns') from error


def make_path(root, *names):
    """The directory below ROOT named by NAMES, each created if missing; returns its descriptor, leaks none."""
    fd = os.dup(root)
    try:
        for name in names:
            child = make_dir(fd, name)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_store(path):
    """The store root: a directory this account owns, mode 0700, reached without a symlink."""
    fd = open_dir(path)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise PromoteError('the cache store is not private to the cache account')
    return fd


def exists(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def is_regular(directory, name):
    """Whether NAME below DIRECTORY is a regular file itself (a symlink to one is not)."""
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
    except OSError:
        return False


class Writer:
    def __init__(self, store, profile, origin, max_bytes, replace=False):
        if not PROFILE.fullmatch(profile):
            raise PromoteError('the cache profile is invalid')
        if type(replace) is not bool:
            raise PromoteError('replace must be true or false')
        self.origin = check_origin(origin)
        self.max_bytes = max_bytes
        # A forced job re-executed everything, so what it promotes is the whole store for this profile: it replaces the
        # entries it emits and removes every other (see purge).
        self.replace = replace
        self.root = open_store(store)
        try:
            self.turbo = make_path(self.root, 'turbo', profile)
            try:
                self.evidence = make_path(self.root, 'evidence', profile)
            except BaseException:
                os.close(self.turbo)
                raise
        except BaseException:
            os.close(self.root)
            raise
        self.temps = []  # (directory fd, name) of every temporary file not yet renamed
        self.installed, self.skipped = [], {}
        self.pending, self.entries, self.stream_left = None, 0, MAX_STREAM
        try:
            self.used, complete = tree_size(self.root)
            if not complete:  # an undercount would let the store grow past its cap: fail closed
                raise PromoteError('the cache store could not be measured completely; nothing is promoted')
        except BaseException:
            self.close()
            raise

    def purge(self):
        """Remove every entry of this profile, the archive of each first so that no half-removed entry can be served.

        A forced job has no remote cache, so every task executed and the stream holds every entry that is valid for its
        commit. An entry it does not hold was made at another commit, and a forced-path input may have differed there: a task
        whose source was reverted would hit it again with a hash that no forced-path check can tell from a good one. A store
        that dies half way through the promote that follows is a store with fewer entries, never one with stale ones."""
        for directory in (self.turbo, self.evidence):
            with os.scandir(directory) as listing:
                names = sorted((entry.name for entry in listing if not entry.is_dir(follow_symlinks=False)),
                               key=lambda name: (not name.endswith(ARCHIVE), name))
            for name in names:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
        self.used, complete = tree_size(self.root)
        if not complete:
            raise PromoteError('the cache store could not be measured completely; nothing is promoted')

    def skip(self, reason):
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def temp(self, directory, data=None, stream=None, size=0):
        """A new private temporary file below DIRECTORY holding DATA, or SIZE bytes of STREAM. Returns its name."""
        name = '.tmp-' + os.urandom(8).hex()
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        self.temps.append((directory, name))
        with os.fdopen(fd, 'wb') as out:
            if data is not None:
                out.write(data)
            else:
                copy(stream, out, size)
            out.flush()
            os.fsync(out.fileno())
        return name

    def drop_temp(self, directory, name):
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass
        self.temps.remove((directory, name))

    def rename(self, directory, temp, final):
        os.rename(temp, final, src_dir_fd=directory, dst_dir_fd=directory)
        self.temps.remove((directory, temp))

    def close(self):
        for directory, name in list(self.temps):
            try:
                os.unlink(name, dir_fd=directory)
            except OSError:
                pass
        for fd in (self.turbo, self.evidence, self.root):
            os.close(fd)

    def run(self, stream):
        """Install what the stream says, believing none of it: the reader runs as the project account, whose code a
        job controls, so every budget and every check below is the writer's own."""
        if stream.readline(len(MAGIC_LINE) + 1) != MAGIC_LINE:
            raise PromoteError('not a promote stream')
        if self.replace:
            self.purge()
        records, ended = 0, False
        while not ended:
            line = stream.readline(MAX_HEADER + 1)
            try:
                header = json.loads(line) if len(line) <= MAX_HEADER and line.endswith(b'\n') else None
            except (ValueError, RecursionError):
                header = None
            if type(header) is not dict or type(header.get('kind')) is not str:
                raise PromoteError('the stream has a malformed record header')
            kind = header['kind']
            if kind == 'end':
                if set(header) != {'kind'} or stream.read(1):
                    raise PromoteError('the stream has data after its end')
                ended = True
                continue
            records += 1
            if records > 3 * MAX_ENTRIES:
                raise PromoteError('the stream has too many records')
            self.record(kind, header, stream)
        if self.pending is not None:
            raise PromoteError('the stream ended with an entry that has no archive')

    def record(self, kind, header, stream):
        name, size = header.get('hash'), header.get('size')
        if kind not in ('report', 'meta', 'archive') or type(name) is not str or not HASH.fullmatch(name):
            raise PromoteError('the stream has an invalid record')
        limit = {'report': MAX_REPORT, 'meta': MAX_META, 'archive': MAX_ARCHIVE}[kind]
        if not is_int(size) or not 0 <= size <= limit:
            raise PromoteError('the stream has an invalid size')
        self.stream_left -= size
        if self.stream_left < 0:
            raise PromoteError('the stream is larger than the writer accepts')
        task = header.get('task')
        if kind in ('report', 'archive'):
            if type(task) is not str or not TASK_ID.fullmatch(task):
                raise PromoteError('the stream has an invalid task')
        if kind == 'archive':
            if type(header.get('test')) is not bool or set(header) != {'kind', 'hash', 'task', 'test', 'size'}:
                raise PromoteError('the stream has an invalid archive record')
        elif set(header) - {'kind', 'hash', 'size', 'task'} or (kind == 'meta' and 'task' in header):
            raise PromoteError('the stream has an invalid record')
        if self.pending is not None and self.pending['name'] != name:
            raise PromoteError('the stream interleaves entries: one has no archive')  # one entry at a time, in memory
        if self.pending is None:
            if self.entries >= MAX_ENTRIES:
                raise PromoteError('the stream has too many entries')
            self.entries += 1
            # Present means complete: an archive WITH its evidence (a store from before evidence existed is completed by
            # the next job that executes the task). A forced job replaces what is there.
            self.pending = {'name': name, 'task': None, 'report': None, 'meta': None,
                            'present': not self.replace and exists(self.turbo, name + ARCHIVE)
                            and is_regular(self.evidence, name + '.json')}
        state = self.pending
        if kind in ('report', 'archive'):
            if state['task'] not in (None, task):
                raise PromoteError('the stream has an invalid task')
            state['task'] = task
        if kind == 'report':
            data = read_exact(stream, size)
            if state['report'] is not None or state['meta'] is not None:
                raise PromoteError('the stream has a report out of order')
            state['report'] = data
            self.check_report(data, name)
            return
        if kind == 'meta':
            data = read_exact(stream, size)
            if state['meta'] is not None:
                raise PromoteError('the stream has two meta records for one entry')
            check_meta(data, name)
            state['meta'] = data
            return
        self.pending = None
        self.archive(name, header, stream, state)

    @staticmethod
    def check_report(data, name):
        try:
            report = json.loads(data)
        except (ValueError, RecursionError):
            report = None
        if not report_ok(report):
            raise PromoteError('a report in the stream is not green')

    def archive(self, name, header, stream, state):
        size, task, test = header['size'], header['task'], header['test']
        if state['meta'] is None:
            raise PromoteError('the stream has an archive before its meta')
        if test != bool(TEST_TASK.fullmatch(task)):  # the writer decides what a test task is, not the stream
            raise PromoteError('the stream disagrees about whether the task is a test')
        if test and state['report'] is None:
            raise PromoteError('the stream has a test archive without its report')
        if not test and state['report'] is not None:
            raise PromoteError('the stream has a report for a task that is not a test')
        if state['report'] is not None:
            body = {'schema': SCHEMA, 'task': task, 'hash': name, 'report': json.loads(state['report']), 'origin': self.origin}
        else:  # not a test: a note that the entry was promoted, by whom and from what
            body = {'schema': SCHEMA_OTHER, 'kind': 'other', 'task': task, 'hash': name, 'origin': self.origin}
        evidence = json.dumps(body, sort_keys=True).encode()
        need = size + len(state['meta']) + len(evidence)  # everything this entry adds to the store
        reason = 'present' if state['present'] else 'over the cap' if self.used + need > self.max_bytes else None
        if reason:
            read_exact(stream, size, discard=True)
            self.skip(reason)
            return
        if size < len(ZSTD_MAGIC):
            raise PromoteError('an archive in the stream is not zstd')
        head = read_exact(stream, len(ZSTD_MAGIC))
        if head != ZSTD_MAGIC:
            raise PromoteError('an archive in the stream is not zstd')
        archive = self.temp(self.turbo, stream=PrefixedStream(head, stream), size=size)  # PrefixedStream replays the magic
        meta = self.temp(self.turbo, data=state['meta'])
        report = self.temp(self.evidence, data=evidence)
        self.rename(self.evidence, report, name + '.json')
        self.rename(self.turbo, meta, name + META)
        self.rename(self.turbo, archive, name + ARCHIVE)  # last: an archive is only visible with its meta and evidence
        self.used += need
        self.installed.append(name)


class PrefixedStream:
    """The first bytes of a stream that were already read, then the rest."""

    def __init__(self, head, stream):
        self.head, self.stream = head, stream

    def read(self, count):
        if self.head:
            block, self.head = self.head[:count], self.head[count:]
            return block
        return self.stream.read(count)


def read_exact(stream, size, discard=False):
    data, left = [], size
    while left:
        block = stream.read(min(left, CHUNK))
        if not block:
            raise PromoteError('the stream ended inside a record')
        left -= len(block)
        if not discard:
            data.append(block)
    return b''.join(data)


def copy(stream, out, size):
    left = size
    while left:
        block = stream.read(min(left, CHUNK))
        if not block:
            raise PromoteError('the stream ended inside a record')
        left -= len(block)
        out.write(block)


def check_meta(data, name):
    try:
        meta = json.loads(data)
    except (ValueError, RecursionError):
        meta = None
    if type(meta) is not dict or meta.get('hash', name) != name:
        raise PromoteError('a meta record is not valid')


def writer(spec, stream):
    store = Writer(spec['store'], spec['profile'], spec['origin'], spec.get('max_bytes', DEFAULT_MAX_BYTES),
                   spec.get('replace', False))
    try:
        store.run(stream)
    finally:
        store.close()
    return {'installed': store.installed, 'skipped': store.skipped}


# ---- restore: the stored evidence of the cache hits a job asks for ---------------------------------------------

def below(directory, *names):
    """The directory below DIRECTORY named by NAMES, opened without following a link; None if any is missing or unsafe."""
    fd = os.dup(directory)
    try:
        for name in names:
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        return None


def check_wanted(wanted):
    if type(wanted) is not list or len(wanted) > MAX_WANTED:
        raise PromoteError(f'restore asks for a list of at most {MAX_WANTED} tasks')
    tasks = set()
    for pair in wanted:
        if (type(pair) is not list or len(pair) != 2 or not all(type(item) is str for item in pair)
                or not TASK_ID.fullmatch(pair[0]) or not TEST_TASK.fullmatch(pair[0]) or not HASH.fullmatch(pair[1])
                or pair[0] in tasks):
            raise PromoteError('restore asks for something that is not one test task and one hash')
        tasks.add(pair[0])
    return wanted


def evidence_problem(raw, task, name):
    """(report, origin) of a stored schema 1 evidence file for this task and hash, or (None, why it cannot be used)."""
    try:
        body = json.loads(raw, object_pairs_hook=no_duplicate_keys)
    except (ValueError, RecursionError, UnicodeDecodeError):
        return None, 'the evidence is not JSON'
    if (type(body) is not dict or set(body) != {'schema', 'task', 'hash', 'report', 'origin'}
            or not is_int(body['schema']) or body['schema'] != SCHEMA):
        return None, 'the evidence is not a test report record'
    if body['task'] != task or body['hash'] != name:
        return None, 'the evidence is for another task or hash'
    try:
        check_origin(body['origin'])
    except PromoteError:
        return None, 'the evidence has no valid provenance'
    if not report_ok(body['report']):
        return None, 'the evidence report is not green'
    return (body['report'], body['origin']), None


def restore(spec):
    """{'entries': [{task, hash, origin, report}], 'missing': [{task, hash, reason}]} for the tasks asked for.

    An entry is restored only when its archive is there as a regular file and its evidence is a regular file holding a
    valid schema 1 record for exactly that task and hash. Anything else is named as missing, never skipped: the caller
    fails the job on it. Nothing is written. A store that is not private to this account is an error."""
    if not PROFILE.fullmatch(spec['profile']):
        raise PromoteError('the cache profile is invalid')
    wanted = check_wanted(spec['wanted'])
    root = open_store(spec['store'])
    entries, missing, total = [], [], 0
    turbo = evidence = None
    try:
        turbo, evidence = below(root, 'turbo', spec['profile']), below(root, 'evidence', spec['profile'])
        for task, name in sorted(wanted):
            reason = None
            if turbo is None or evidence is None:
                reason = 'the store has no evidence for this profile'
            else:
                try:
                    fd, _ = open_regular(turbo, name + ARCHIVE, MAX_ARCHIVE)
                    os.close(fd)
                except PromoteError:
                    reason = 'the entry has no archive'
            if reason is None:
                try:
                    found, reason = evidence_problem(read_file(evidence, name + '.json', MAX_EVIDENCE), task, name)
                except PromoteError:
                    found, reason = None, 'there is no evidence for this entry'
            if reason is not None:
                missing.append({'task': task, 'hash': name, 'reason': reason})
                continue
            report, origin = found
            total += len(json.dumps(report))
            if total > MAX_RESTORE:
                raise PromoteError('the evidence to restore is larger than the restore accepts')
            entries.append({'task': task, 'hash': name, 'origin': origin, 'report': report})
    finally:
        for fd in (turbo, evidence, root):
            if fd is not None:
                os.close(fd)
    return {'entries': entries, 'missing': missing}


# ---- store maintenance: size, eviction, wipe -----------------------------------------------------------------

def tree_size(root):
    """(bytes, complete) for everything below the store's `turbo` and `evidence` trees.

    Every entry counts, whatever it is (an unexpected file, a symlink, a temporary file), by its own size and never
    through a link. The walk is bounded by MAX_STORE_FILES entries and MAX_WIPE_DEPTH levels; if either bound cuts
    it short, or anything could not be read, `complete` is False and the total is only a lower bound, which a caller
    that enforces a cap must not trust."""
    state = {'total': 0, 'seen': 0, 'complete': True}

    def walk(fd, depth):
        if depth > MAX_WIPE_DEPTH:
            state['complete'] = False
            return
        with os.scandir(fd) as entries:
            for entry in entries:
                state['seen'] += 1
                if state['seen'] > MAX_STORE_FILES:
                    state['complete'] = False
                    return
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, DIR, dir_fd=fd)
                        try:
                            walk(child, depth + 1)
                        finally:
                            os.close(child)
                    else:
                        state['total'] += info.st_size
                except OSError:
                    state['complete'] = False

    for name in ('turbo', 'evidence'):
        try:
            child = os.open(name, DIR, dir_fd=root)
        except FileNotFoundError:
            continue
        except OSError:
            state['complete'] = False
            continue
        try:
            walk(child, 0)
        finally:
            os.close(child)
    return state['total'], state['complete']


def unlink(directory, name):
    try:
        os.unlink(name, dir_fd=directory)
        return True
    except OSError:
        return False


def evict(spec, now=None):
    """Remove entries by last hit (the archive's mtime): stale ones first, then the oldest until the store fits its cap.

    The answer says whether the scan was complete (`complete`). A scan that hits a bound (too many files, too many
    profiles, an unreadable name) still removes what it saw to be stale or over the cap, but its `bytes` is then a lower
    bound and `complete` is False; the writer refuses to promote into a store it cannot measure completely."""
    now = time.time() if now is None else now
    max_bytes = spec.get('max_bytes', DEFAULT_MAX_BYTES)
    max_age = spec.get('max_age_days', DEFAULT_MAX_AGE_DAYS) * 86400
    keep_profile = spec.get('keep_profile')
    root = open_store(spec['store'])
    entries, removed = [], {'entries': 0, 'bytes': 0, 'temp_or_orphan': 0, 'freed': 0}
    scan = {'seen': 0, 'complete': True}
    try:
        turbo_root, evidence_root = make_dir(root, 'turbo'), make_dir(root, 'evidence')
        try:
            profiles = []
            with os.scandir(turbo_root) as listing:
                for item in listing:
                    scan['seen'] += 1
                    if scan['seen'] > MAX_STORE_FILES:
                        scan['complete'] = False
                        break
                    if PROFILE.fullmatch(item.name) and item.is_dir(follow_symlinks=False):
                        profiles.append(item.name)
            profiles.sort()
            if len(profiles) > MAX_PROFILES:  # the rest are not looked at, and the answer says so
                scan['complete'] = False
                profiles = profiles[:MAX_PROFILES]
            total, measured = tree_size(root)  # everything in the store, not only what this scan groups into entries
            scan['complete'] = scan['complete'] and measured
            for profile in profiles:
                turbo = os.open(profile, DIR, dir_fd=turbo_root)
                try:
                    try:
                        evidence = os.open(profile, DIR, dir_fd=evidence_root)
                    except OSError:
                        evidence = None
                    try:
                        collect(turbo, evidence, profile, entries, now, scan, removed)
                    finally:
                        if evidence is not None:
                            os.close(evidence)
                finally:
                    os.close(turbo)
            doomed = [e for e in entries if e['hit'] < now - max_age]
            kept = sorted((e for e in entries if e['hit'] >= now - max_age), key=lambda e: (e['hit'], e['name']))
            total -= sum(e['size'] for e in doomed) + removed['freed']
            while kept and total > max_bytes:
                victim = kept.pop(0)
                total -= victim['size']
                doomed.append(victim)
            for entry in doomed:
                remove_entry(entry, turbo_root, evidence_root, removed)
            for profile in profiles:
                if profile != keep_profile:
                    for directory in (turbo_root, evidence_root):
                        try:
                            os.rmdir(profile, dir_fd=directory)
                        except OSError:
                            pass
        finally:
            os.close(turbo_root)
            os.close(evidence_root)
    finally:
        os.close(root)
    removed['remaining'] = len(entries) - removed['entries']
    removed['complete'] = scan['complete']
    del removed['freed']
    return removed


def collect(turbo, evidence, profile, entries, now, scan, removed):
    """Group one profile's files into entries; delete stale temporary files and orphans on the way."""
    groups = {}
    with os.scandir(turbo) as listing:
        for item in listing:
            scan['seen'] += 1
            if scan['seen'] > MAX_STORE_FILES:
                scan['complete'] = False
                break
            if item.name.startswith('.tmp-'):
                info = item.stat(follow_symlinks=False)
                if now - info.st_mtime > STALE_TEMP_SECONDS and unlink(turbo, item.name):
                    removed['temp_or_orphan'] += 1
                    removed['freed'] += info.st_size
                continue
            match = ENTRY_NAME.fullmatch(item.name)
            if not match or not item.is_file(follow_symlinks=False):
                continue
            group = groups.setdefault(item.name[:16], {'archive': None, 'meta': 0})
            info = item.stat(follow_symlinks=False)
            if match.group(1) == ARCHIVE:
                group['archive'] = (info.st_size, info.st_mtime)
            else:
                group['meta'] = info.st_size
    evidence_sizes = {}
    if evidence is not None:
        with os.scandir(evidence) as listing:
            for item in listing:
                scan['seen'] += 1
                if scan['seen'] > MAX_STORE_FILES:
                    scan['complete'] = False
                    break
                stem = item.name[:-5]
                if item.name.endswith('.json') and HASH.fullmatch(stem) and item.is_file(follow_symlinks=False):
                    evidence_sizes[stem] = item.stat(follow_symlinks=False)
                elif item.name.startswith('.tmp-'):
                    info = item.stat(follow_symlinks=False)
                    if now - info.st_mtime > STALE_TEMP_SECONDS and unlink(evidence, item.name):
                        removed['temp_or_orphan'] += 1
                        removed['freed'] += info.st_size
    for name, group in groups.items():
        if group['archive'] is None:
            info = evidence_sizes.pop(name, None)
            # a meta or evidence file with no archive is a partial install (the archive is renamed last): never served
            if unlink(turbo, name + META):
                removed['temp_or_orphan'] += 1
                removed['freed'] += group['meta']
            if info is not None and unlink(evidence, name + '.json'):
                removed['temp_or_orphan'] += 1
                removed['freed'] += info.st_size
            continue
        size, hit = group['archive']
        evidence_info = evidence_sizes.pop(name, None)
        entries.append({'profile': profile, 'name': name, 'hit': hit,
                        'size': size + group['meta'] + (evidence_info.st_size if evidence_info else 0)})
    for name, info in evidence_sizes.items():  # evidence whose entry is gone
        if unlink(evidence, name + '.json'):
            removed['temp_or_orphan'] += 1
            removed['freed'] += info.st_size


def remove_entry(entry, turbo_root, evidence_root, removed):
    """Archive first (it makes an entry visible), then meta, then evidence."""
    try:
        turbo = os.open(entry['profile'], DIR, dir_fd=turbo_root)
    except OSError:
        return
    try:
        if not unlink(turbo, entry['name'] + ARCHIVE):
            return
        unlink(turbo, entry['name'] + META)
    finally:
        os.close(turbo)
    try:
        evidence = os.open(entry['profile'], DIR, dir_fd=evidence_root)
    except OSError:
        evidence = None
    if evidence is not None:
        unlink(evidence, entry['name'] + '.json')
        os.close(evidence)
    removed['entries'] += 1
    removed['bytes'] += entry['size']


def empty_dir(fd, depth=0):
    """Remove everything below the directory FD without following a link; returns the number of files removed."""
    count = 0
    if depth > MAX_WIPE_DEPTH:
        raise PromoteError('the cache is nested deeper than it ever is')
    with os.scandir(fd) as entries:
        names = [(e.name, e.is_dir(follow_symlinks=False)) for e in itertools.islice(entries, MAX_STORE_FILES)]
    for name, is_dir in names:
        if is_dir:
            child = os.open(name, DIR, dir_fd=fd)
            try:
                count += empty_dir(child, depth + 1)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)  # a symlink is unlinked, never followed
            count += 1
    return count


def wipe(spec):
    root = open_store(spec['store'])
    removed = 0
    try:
        for name in ('turbo', 'evidence'):
            try:
                child = os.open(name, DIR, dir_fd=root)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise PromoteError(f'{name} is not a directory the cache owns') from error
            try:
                removed += empty_dir(child)
            finally:
                os.close(child)
    finally:
        os.close(root)
    return {'removed': removed}


def main(argv):
    mode, spec = argv[0], json.loads(argv[1])
    try:
        if mode == 'reader':
            out = sys.stdout.buffer
            summary = reader(spec, out)
            out.flush()
            print(json.dumps(summary, sort_keys=True), file=sys.stderr)
        elif mode == 'writer':
            print(json.dumps(writer(spec, sys.stdin.buffer), sort_keys=True))
        elif mode == 'evict':
            print(json.dumps(evict(spec), sort_keys=True))
        elif mode == 'wipe':
            print(json.dumps(wipe(spec), sort_keys=True))
        elif mode == 'restore':
            print(json.dumps(restore(spec), sort_keys=True))
        else:
            raise PromoteError('unknown mode')
    except PromoteError as error:
        print(json.dumps({'error': printable(error)}), file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except SystemExit:
        raise
    except BaseException as error:  # noqa: BLE001  (the caller needs a nonzero exit, not a traceback with paths)
        print(json.dumps({'error': type(error).__name__}), file=sys.stderr)
        raise SystemExit(1)
