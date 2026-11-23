"""The host-side cache ledger: what the guest's Turbo cache store is known to hold, per project.

A job of a project that turned the cache on may carry the test reports of cache hits only if nothing the caller's
profile calls a forced path (`force_full_paths`) changed since the last job that filled the store. The controller
decides that from this ledger and from git history, which the guest does not have; the commit never decides it.

The unit is a host plus its desktop-ci state directory (the one `desktop.lock` lives in), keyed by project, not by
caller: every caller on the host that shares the directory shares one ledger per project. This module takes no lock of
its own. It relies on the machine lock the caller holds across the whole read, decide, run, write sequence.

    <state>/ledger/<project>.json   0600, in a 0700 directory, written by temp file, fsync and rename

Reading never raises into a job: a ledger that is missing, unreadable, oversized, malformed, for another toolchain, or
copied from another directory is treated as absent, and absent means the next job is forced (re-executes everything).
Writing raises LedgerError; the one write a caller must not go on without is a forced job's `pending` marker.

The guest side of the same rule: a confirmed forced promote REPLACES THE WHOLE STORE for its profile (the writer removes
every entry the forced job did not emit, cache_promote.Writer.purge). A forced job has no remote cache, so it executed every
task and emitted every entry valid at its commit; an older entry, made at a commit where a forced-path input may have
differed, is invalid, and a later revert of a task's source alone would otherwise hit it again.

A job that was forced writes `pending` before it starts. A clean ending clears it. Anything else leaves it, and a ledger
with `pending` forces the next job: a forced job at a commit that changed a forced path may have installed some entries
and then failed to say so, and the next job must not carry them if it reverts that change. A job that was not forced has
no forced-path change against the base, so whatever it installs is consistent with the base and needs no marker.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import secrets
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import protocol, source

SCHEMA = 1
MAX_BYTES = 65536
MAX_HISTORY = 20
MAX_REASON = 200
# A forced green dated further ahead of the clock than this is not trusted to be recent (see `_unforced_bound`).
MAX_FUTURE_SKEW_SECONDS = 3600
CACHE_MODES = ('used', 'forced', 'unavailable')
GREEN_KEYS = {'commit', 'tree', 'job_id', 'finished_at', 'cache', 'tests_passed', 'report_counts'}
TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
JOB_ID = re.compile(r'[0-9a-f]{32}')
REPORT_NAME = re.compile(r'[A-Za-z0-9@+._#:-]{1,200}\.json')
PROJECT = re.compile(r'[a-z][a-z0-9]*(-[a-z0-9]+)*')

GREEN_CONFIRMED, GREEN_UNCONFIRMED, RED, UNKNOWN = 'green_confirmed', 'green_unconfirmed', 'red', 'unknown'
OUTCOMES = (GREEN_CONFIRMED, GREEN_UNCONFIRMED, RED, UNKNOWN)


class LedgerError(Exception):
    """The ledger could not be written (the message is safe to print)."""


@dataclass(frozen=True)
class Decision:
    forced: bool
    reason: str | None  # why it is forced; None when the job may carry
    base: str | None  # the commit the diff was taken against, when the job may carry


def state_dir() -> Path:
    """The directory `desktop.lock` lives in (the same expression as remote.lock_paths)."""
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'desktop-ci'


def printable(text: object, limit: int = MAX_REASON) -> str:
    return ''.join(c if ' ' <= c <= '~' else '?' for c in str(text))[:limit]


def now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def green_record(*, commit: str, tree: str, job_id: str, cache: str, tests_passed: int, report_counts: dict,
                 finished_at: str | None = None) -> dict:
    """One confirmed green, as the ledger and the nightly's comparison keep it."""
    return {'commit': commit, 'tree': tree, 'job_id': job_id, 'finished_at': finished_at or now(), 'cache': cache,
            'tests_passed': tests_passed, 'report_counts': dict(sorted(report_counts.items()))}


def _int(value: object) -> bool:
    return type(value) is int and value >= 0


def _green_problem(green: object) -> str | None:
    if type(green) is not dict or set(green) != GREEN_KEYS:
        return 'a green record has the wrong fields'
    if not all(type(green[k]) is str for k in ('commit', 'tree', 'job_id', 'finished_at', 'cache')):
        return 'a green record has a non-text field'
    if not (protocol.HEX40.fullmatch(green['commit']) and protocol.HEX40.fullmatch(green['tree'])
            and JOB_ID.fullmatch(green['job_id']) and TIMESTAMP.fullmatch(green['finished_at'])
            and green['cache'] in CACHE_MODES):
        return 'a green record has a malformed value'
    counts = green['report_counts']
    if (not _int(green['tests_passed']) or type(counts) is not dict or len(counts) > protocol.MAX_REPORTS
            or not all(type(k) is str and REPORT_NAME.fullmatch(k) and _int(v) for k, v in counts.items())):
        return 'a green record has bad counts'
    return None


def _shape_problem(data: object, project: str, identity: str, state: str) -> str | None:
    """Why DATA is not a usable ledger of this project, identity and directory, or None."""
    if type(data) is not dict or set(data) != {'schema', 'project', 'identity', 'state_dir', 'green', 'history',
                                               'pending', 'distrusted'}:
        return 'the ledger has the wrong fields'
    if type(data['schema']) is not int or data['schema'] != SCHEMA:
        return 'the ledger is of another schema'
    if data['project'] != project:
        return 'the ledger is for another project'
    if data['identity'] != identity:
        return 'the ledger is for another toolchain (pins or Turbo version changed)'
    if data['state_dir'] != state:
        return 'the ledger was copied or moved from another directory'
    history = data['history']
    if type(history) is not list or len(history) > MAX_HISTORY:
        return 'the ledger history is malformed'
    for green in history + ([data['green']] if data['green'] is not None else []):
        problem = _green_problem(green)
        if problem:
            return problem
    if data['green'] is not None and (not history or history[0] != data['green']):
        return 'the ledger base is not its newest green'
    pending = data['pending']
    if pending is not None and (type(pending) is not dict or set(pending) != {'job_id', 'commit', 'started_at'}
                                or not (type(pending['job_id']) is str and JOB_ID.fullmatch(pending['job_id'])
                                        and type(pending['commit']) is str and protocol.HEX40.fullmatch(pending['commit'])
                                        and type(pending['started_at']) is str
                                        and TIMESTAMP.fullmatch(pending['started_at']))):
        return 'the ledger pending marker is malformed'
    distrusted = data['distrusted']
    if distrusted is not None and (type(distrusted) is not dict or set(distrusted) != {'reason', 'at'}
                                   or type(distrusted['reason']) is not str or len(distrusted['reason']) > MAX_REASON
                                   or type(distrusted['at']) is not str or not TIMESTAMP.fullmatch(distrusted['at'])):
        return 'the ledger distrust marker is malformed'
    return None


class GitProbe:
    """What `decide` asks git about a repository: is a commit there, and did a forced path change between two."""

    def __init__(self, repo: Path, paths: list[str]):
        self.repo, self.paths = repo, paths

    def has_commit(self, commit: str) -> bool:
        try:
            source.git(self.repo, 'rev-parse', '--verify', '--quiet', f'{commit}^{{commit}}')
            return True
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
            return False

    def changed(self, base: str, commit: str) -> bool | None:
        """True if a forced path differs between BASE and COMMIT, None if git could not say."""
        if not self.paths:
            return False
        try:
            return bool(source.git(self.repo, 'diff', '--name-only', '--no-renames', '-z', base, commit, '--', *self.paths))
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
            return None


def remove(project: str, state: Path | None = None) -> bool:
    """Delete PROJECT's ledger without reading it (what `cache wipe` does before it empties the store): True if one was
    there. Any ledger, even a corrupt one or one for another toolchain, goes, because the store it described is going."""
    if not PROJECT.fullmatch(project) or len(project) > 64:
        raise LedgerError('the project name is not valid for a ledger')
    path = Path(os.path.realpath(state or state_dir())) / 'ledger' / f'{project}.json'
    try:
        os.unlink(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        raise LedgerError(f'the ledger could not be removed ({type(error).__name__})') from None


class Ledger:
    def __init__(self, project: str, identity: str, state: Path | None = None):
        if not PROJECT.fullmatch(project) or len(project) > 64:
            raise LedgerError('the project name is not valid for a ledger')
        self.project, self.identity = project, identity
        self.state = Path(os.path.realpath(state or state_dir()))
        self.directory = self.state / 'ledger'
        self.path = self.directory / f'{project}.json'
        self.data: dict | None = None
        self.note: str | None = 'no ledger'
        self.load()

    # ---- reading -----------------------------------------------------------------------------------------

    def load(self) -> dict | None:
        """The ledger, or None (see `note` for why): never raises."""
        self.data, self.note = None, 'no ledger'
        try:
            dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError:
            self.note = 'the ledger directory cannot be opened'
            return None
        try:
            try:
                fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError:
                self.note = 'the ledger cannot be opened (not a plain file?)'
                return None
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    self.note = 'the ledger is not a regular file'
                    return None
                raw = os.read(fd, MAX_BYTES + 1)
            except OSError:
                self.note = 'the ledger cannot be read'
                return None
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)
        if len(raw) > MAX_BYTES:
            self.note = 'the ledger is too large'
            return None
        try:
            data = json.loads(raw, object_pairs_hook=protocol._no_duplicates, parse_constant=protocol._invalid_constant)
        except (ValueError, UnicodeDecodeError, RecursionError, protocol.ResultError):
            self.note = 'the ledger is not valid JSON'
            return None
        problem = _shape_problem(data, self.project, self.identity, str(self.state))
        if problem:
            self.note = problem
            return None
        self.data, self.note = data, None
        return data

    # ---- the decision --------------------------------------------------------------------------------------

    def decide(self, probe: GitProbe, commit: str, *, max_carried: int | None = None, requested: bool = False,
               max_unforced_age_hours: int | None = None, max_unforced_greens: int | None = None,
               at: float | None = None) -> Decision:
        """Whether the job at COMMIT must re-execute everything (forced), and why. First reason wins.

        MAX_UNFORCED_AGE_HOURS and MAX_UNFORCED_GREENS are the profile's optional bound on cache drift (None: not set, and
        the decision is exactly what it was before they existed). AT is the time the age is measured at, in seconds since
        the epoch; it defaults to the wall clock, and a test passes its own."""
        if requested:
            return Decision(True, 'requested', None)
        if max_carried == 0:
            return Decision(True, 'the profile allows no carried reports (max_carried is 0)', None)
        data = self.data
        if data is None:
            return Decision(True, self.note or 'no ledger', None)
        if data['distrusted'] is not None:
            return Decision(True, 'distrusted: ' + data['distrusted']['reason'], None)
        if data['pending'] is not None:
            return Decision(True, 'an earlier forced job did not finish cleanly', None)
        base = data['green']
        if base is None:
            return Decision(True, 'no confirmed green base', None)
        if max_unforced_age_hours is not None or max_unforced_greens is not None:
            reason = self._unforced_bound(data['history'], max_unforced_age_hours, max_unforced_greens,
                                          time.time() if at is None else at)
            if reason is not None:
                return Decision(True, reason, None)
        if not probe.has_commit(base['commit']):
            return Decision(True, 'the base commit is not in this repository', None)
        changed = probe.changed(base['commit'], commit)
        if changed is None:
            return Decision(True, 'git could not compare the base with this commit', None)
        if changed:
            return Decision(True, 'a forced path changed since the base', None)
        return Decision(False, None, base['commit'])

    @staticmethod
    def _unforced_bound(history: list[dict], age_hours: int | None, max_greens: int | None, at: float) -> str | None:
        """Why the newest FORCED green in HISTORY (newest first) is too old, or None when it is not.

        A forced job re-executes everything and replaces the whole store, so the newest forced green is the last time the
        store was known to be made of nothing but fresh results; every green after it may have carried. It is too old when
        it is older than AGE_HOURS (strictly: a green exactly that old is not), or when MAX_GREENS greens were recorded
        after it. No forced green in the history at all (never one, or one trimmed off by the count or the byte cap) is too
        old: the ledger cannot show when the store was last cold, so the safe reading is "long ago". A bound that is not
        set is not checked.

        The age is read off the green's `finished_at` against AT. A green dated up to MAX_FUTURE_SKEW_SECONDS ahead of AT
        (the clock stepped back a little) is age zero, so it counts as not old only until AT passes it; one dated further
        ahead is not believed and forces, so a clock that was once far ahead cannot switch the age bound off. A date that
        cannot be read forces too."""
        newest = next(((n, g) for n, g in enumerate(history) if g['cache'] == 'forced'), None)
        if newest is None:
            return 'no forced green in the ledger history, so the cache drift cannot be bounded'
        since, forced = newest  # the greens newer than it are the ones before it in the list
        if age_hours is not None:
            try:
                finished = calendar.timegm(time.strptime(forced['finished_at'], '%Y-%m-%dT%H:%M:%SZ'))
            except (ValueError, OverflowError):
                return 'the newest forced green has a date that cannot be read'
            if finished - at > MAX_FUTURE_SKEW_SECONDS:
                return 'the newest forced green is dated in the future (the clock moved back?)'
            if at - finished > age_hours * 3600:
                return f'the newest forced green is older than {age_hours} hours (max_unforced_age_hours is {age_hours})'
        if max_greens is not None and since >= max_greens:
            return f'{since} greens followed the last forced green (max_unforced_greens is {max_greens})'
        return None

    # ---- the lifecycle of a job ----------------------------------------------------------------------------

    def begin(self, job_id: str, commit: str, forced: bool) -> None:
        """Before a job starts. A forced job leaves a `pending` marker; if that cannot be written, raises LedgerError."""
        if not forced:
            return
        if self.data is not None and self.data['pending'] is not None:
            return  # an earlier job's marker stays: only a forced green may clear it, never this job's red
        data = self._editable()
        data['pending'] = {'job_id': job_id, 'commit': commit, 'started_at': now()}
        self._write(data)

    def settle(self, outcome: str, *, forced: bool, job_id: str | None = None, green: dict | None = None) -> None:
        """After a job. OUTCOME is one of OUTCOMES; GREEN is the green record for `green_confirmed`.

        Forced: a confirmed green becomes the base and clears `pending` and `distrusted` (it re-executed and replaced
        everything it ran); a validated red clears `pending` only if the marker is its own (JOB_ID; a red job promoted
        nothing, but an earlier job's marker still stands); an unconfirmed green or an unknown outcome leaves `pending`. Not forced: only a confirmed green changes anything (it becomes the base)."""
        if outcome not in OUTCOMES:
            raise LedgerError('unknown outcome')
        if outcome == GREEN_CONFIRMED and (green is None or _green_problem(green)):
            raise LedgerError('a confirmed green needs a well-formed green record')
        if not forced and outcome != GREEN_CONFIRMED:
            return
        data = self.data if self.data is not None else (self._fresh() if forced else None)
        if data is None:
            return
        data = json.loads(json.dumps(data))
        if outcome == GREEN_CONFIRMED:
            history = [green] + [g for g in data['history'] if g['job_id'] != green['job_id']]
            data['history'] = history[:MAX_HISTORY]
            data['green'] = green
            if forced:
                data['pending'], data['distrusted'] = None, None
        elif outcome == RED:
            if data['pending'] is None or data['pending']['job_id'] != job_id:
                return  # not this job's marker (or none): a red job promoted nothing and proves nothing about the store
            data['pending'] = None
        else:
            return  # an unconfirmed green or an unknown outcome of a forced job: `pending` stays as `begin` left it
        self._write(data)

    def distrust(self, reason: str) -> None:
        """Mark the store untrusted: the next job is forced, and a forced green clears it."""
        data = self._editable()
        data['distrusted'] = {'reason': printable(reason), 'at': now()}
        self._write(data)

    def latest_same_tree(self, tree: str) -> dict | None:
        """The newest confirmed green on TREE, or None."""
        if self.data is None:
            return None
        return next((g for g in self.data['history'] if g['tree'] == tree), None)

    def wipe(self) -> bool:
        """Delete the ledger (the store is being emptied, or is no longer to be believed). True if one was removed."""
        self.data, self.note = None, 'no ledger'
        try:
            os.unlink(self.path)
            return True
        except FileNotFoundError:
            return False
        except OSError as error:
            raise LedgerError(f'the ledger could not be removed ({type(error).__name__})') from None

    # ---- writing ---------------------------------------------------------------------------------------------

    def _fresh(self) -> dict:
        return {'schema': SCHEMA, 'project': self.project, 'identity': self.identity, 'state_dir': str(self.state),
                'green': None, 'history': [], 'pending': None, 'distrusted': None}

    def _editable(self) -> dict:
        return json.loads(json.dumps(self.data)) if self.data is not None else self._fresh()

    def _write(self, data: dict) -> None:
        """Temp file in the ledger directory, fsync, rename over the ledger, fsync the directory."""
        raw = self._fit(data)
        temp = '.tmp-' + secrets.token_hex(8)
        dir_fd = None
        try:
            os.makedirs(self.directory, 0o700, exist_ok=True)
            dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(raw)
                    out.flush()
                    os.fsync(out.fileno())
            except BaseException:
                self._drop(dir_fd, temp)
                raise
            try:
                os.rename(temp, self.path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                self._drop(dir_fd, temp)
                raise
            os.fsync(dir_fd)
        except OSError as error:
            raise LedgerError(f'the ledger could not be written ({type(error).__name__})') from None
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        self.data, self.note = data, None

    @staticmethod
    def _fit(data: dict) -> bytes:
        """The serialized DATA within MAX_BYTES, dropping the OLDEST history entries until it fits (the count cap alone is
        not a byte cap: a green with 64 long report names is about 14 KB). The base, which is the newest entry, is never
        dropped; if it alone does not fit, that is an error."""
        while True:
            raw = (json.dumps(data, sort_keys=True, indent=1) + '\n').encode()
            if len(raw) <= MAX_BYTES:
                return raw
            if len(data['history']) <= 1:
                raise LedgerError('the ledger would be too large')
            data['history'] = data['history'][:-1]

    @staticmethod
    def _drop(dir_fd: int, name: str) -> None:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass
