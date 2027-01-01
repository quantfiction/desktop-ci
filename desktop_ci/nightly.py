"""`desktop-ci nightly`: one forced, cold job at a branch tip, compared with what the cache has been saying.

    desktop-ci nightly --repo DIR --branch NAME --require FILE --between HH:MM-HH:MM [--project NAME] [--result FILE]
                       [--lock FILE]... [--wait-seconds N] [--hold-dir DIR] [--hold-max-age-hours H]

The cache lets a job count the test reports of cache hits it did not run. This is the check that the cache is not
lying: it re-executes everything (`force`, so no remote cache and the config's `forced_env`; `nightly`, so also its `nightly_env`) at the tip of NAME as the
caller's repo has it (no fetch), validates the result as `run` does, runs the full `verify-receipt` check, and compares
it with the latest confirmed green on the same tree in the ledger. A forced green refreshes the cache's entries and
becomes the ledger's base.

The job's request carries `nightly: true` (no other request does), and only then does the guest add `[cache] nightly_env`
to the environment of the `application-checks` step, on top of `forced_env`: the extra checks only the nightly runs (a
cold full gate test, a second typecheck). Both tables are in the config, so the config hash covers them and a commit
cannot change what the nightly forces without changing what `verify-receipt` ties the receipt to. The nightly's green
replaces the project store like any forced green.

It never gets in the way of other desktop work. It does nothing (exit 75, one record) unless the local time is inside
--between (required: there is no default and no "run now"), the window (an absolute deadline, taken once) still has the config's job limit plus the transport, verification and export margin, no
file in the hold directory (default <state>/hold.d) is younger than --hold-max-age-hours (default 8: that is how Argus, or
anyone, says "this slot is mine": touch hold.d/argus), and every lock `run` would take is free. The locks are probed
without blocking, in the order `run` takes them, and all are released if one is busy; --wait-seconds keeps probing for that
long. The window and hold files are checked again once the locks are held, and once more right before the job is sent (after
the commit is exported), because everything before that is time the window no longer has.

    exit 0  the cold job is green and agrees       1  it is red (a new commit may be broken, or a test is flaky)
    2  usage                                       3  the desktop was unavailable, or its result was invalid
    4  the cache and the cold run DISAGREE         75 deferred: nothing ran

Exit 4 marks the ledger distrusted, so the next gate job is forced and, if green, replaces every entry. Nothing is wiped.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import cachejob
from . import ledger as ledger_mod
from . import protocol, receipt, recording, source

EXIT_GREEN, EXIT_RED, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_DISAGREE, EXIT_DEFERRED = 0, 1, 2, 3, 4, 75
HOLD_MAX_AGE_HOURS = 8.0
# What a job costs beyond its unit's `job_seconds`, with the machine locks held and the window running out: the controller
# waits `job_seconds + 90` for the guest (remote.run_job), `verify-receipt` runs after it, and before the job is sent the
# commit is exported and packed on this host (EXPORT_ALLOWANCE, only part of the admission: the job is re-checked right
# before it is sent, when the export is done).
TRANSPORT_SLACK = 90
VERIFY_SLACK = 60
EXPORT_ALLOWANCE = 300
RESERVE_AFTER = TRANSPORT_SLACK + VERIFY_SLACK
BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,99}')
BETWEEN = re.compile(r'([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)')

AGREES, COUNT_DRIFT, RED, RED_FLAKY, DISAGREEMENT = 'agrees', 'count_drift', 'red', 'red_flaky', 'disagreement'


def say(message: str) -> None:
    print(f'[nightly] {message}', file=sys.stderr, flush=True)


class Deferred(Exception):
    """The nightly may not start now; the message is the one-line reason."""


# ---- when it may run -----------------------------------------------------------------------------------------

def parse_between(text: str) -> tuple[int, int]:
    """(start, end) in minutes after midnight, local time. The window may cross midnight; start == end is refused."""
    match = BETWEEN.fullmatch(text or '')
    if not match:
        raise ValueError('--between must be HH:MM-HH:MM (24 hour, local time)')
    start, end = int(match[1]) * 60 + int(match[2]), int(match[3]) * 60 + int(match[4])
    if start == end:
        raise ValueError('--between must not start and end at the same time')
    return start, end


def window_seconds_left(now: datetime, window: tuple[int, int]) -> int:
    """Seconds until the window closes, or 0 if NOW is outside it."""
    start, end = window
    minute = now.hour * 60 + now.minute
    inside = start <= minute < end if start < end else (minute >= start or minute < end)
    if not inside:
        return 0
    left = (end - minute) % (24 * 60)
    return left * 60 - now.second


def window_deadline(now: datetime, window: tuple[int, int]) -> datetime | None:
    """The moment the window closes, as an absolute time, or None if NOW is outside it. Later checks subtract from this one
    value, so a lock wait or an export cannot make the window look longer than it is."""
    left = window_seconds_left(now, window)
    return now + timedelta(seconds=left) if left > 0 else None


def hold_files(hold_dir: Path, now_ts: float, max_age_hours: float) -> list[str]:
    """The names of regular files in HOLD_DIR younger than the maximum age: someone has claimed the slot."""
    try:
        entries = list(os.scandir(hold_dir))
    except (FileNotFoundError, NotADirectoryError):
        return []
    held = []
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if entry.is_file(follow_symlinks=False) and now_ts - info.st_mtime < max_age_hours * 3600:
            held.append(entry.name)
    return sorted(held)


def may_start(deadline: datetime, need: float, now: datetime, hold_dir, max_age_hours, clock) -> None:
    """Raise Deferred unless the window still has NEED seconds before DEADLINE and no hold file is fresh."""
    left = (deadline - now).total_seconds()
    if left < need:
        raise Deferred(f'the window has {max(0, int(left)) // 60} minutes left and the job needs {int(need) // 60}')
    held = hold_files(hold_dir, clock(), max_age_hours)
    if held:
        raise Deferred('hold file: ' + ', '.join(held)[:100])


class Locks:
    """The machine locks, taken without blocking in the order `run` takes them; released together."""

    def __init__(self, paths: list[Path]):
        self.paths, self.held = paths, []

    def try_all(self) -> str | None:
        """None if every lock was taken, else the path of the first busy one (and nothing stays held)."""
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, 'a')
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                self.release()
                return str(path)
            self.held.append(handle)
        return None

    def release(self) -> None:
        for handle in self.held:
            handle.close()
        self.held = []


def take_locks(locks: Locks, wait_seconds: int, sleep, clock) -> None:
    deadline = clock() + max(0, wait_seconds)
    while True:
        busy = locks.try_all()
        if busy is None:
            return
        if clock() >= deadline:
            raise Deferred(f'a desktop lock is busy ({busy})')
        sleep(min(5.0, max(0.0, deadline - clock())))


# ---- the comparison ------------------------------------------------------------------------------------------

def compare(cold_green: bool, cold_counts: dict, earlier: dict | None) -> tuple[str, int, str]:
    """(outcome, exit, reason) for a cold result against the earlier same-tree confirmed green, if any.

    Only a green that was SERVED FROM THE CACHE (`used`) is in question. A green that executed everything itself (cache
    `forced` or `unavailable`) is a cold run, so a red-cold against it is a flaky test, not a cache fault. The counts are
    compared one way: a cold run may have MORE tests (a forced run sets `forced_env`, which can switch on tests a normal run
    skips), never fewer, and every report the cached green had must be there."""
    cached = earlier is not None and earlier['cache'] == 'used'
    if not cold_green:
        if cached:
            return DISAGREEMENT, EXIT_DISAGREE, f'job {earlier["job_id"][:8]} was green from the cache; the cold run is red'
        return (RED_FLAKY if earlier is not None else RED), EXIT_RED, 'the cold run is red'
    if cached:
        short = sorted(name for name, count in earlier['report_counts'].items() if cold_counts.get(name, -1) < count)
        if short:
            return COUNT_DRIFT, EXIT_DISAGREE, (f'job {earlier["job_id"][:8]} counted more tests than the cold run in '
                                                f'{len(short)} report(s), first {short[0][:60]}')
    return AGREES, EXIT_GREEN, 'the cold run is green'


def record(state: Path, project: str, row: dict) -> None:
    """One JSON line in <state>/nightly/<project>.jsonl. Best effort: a record that cannot be written is not an error."""
    directory = state / 'nightly'
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(directory / f'{project}.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (json.dumps(row, sort_keys=True) + '\n').encode())
        finally:
            os.close(fd)
    except OSError:
        say('the nightly record could not be written')


# ---- the command ---------------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    def fail(message: str):
        print(f'desktop-ci nightly: {message}', file=sys.stderr)
        raise SystemExit(EXIT_USAGE)

    p = argparse.ArgumentParser(prog='desktop-ci nightly', description=__doc__, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.error = fail
    p.add_argument('--repo', default='.')
    p.add_argument('--branch', required=True)
    p.add_argument('--project')
    p.add_argument('--require', required=True, help='the trusted required profile (the caller\'s, never the commit\'s)')
    p.add_argument('--between', required=True, help='HH:MM-HH:MM local time: the only hours it may start in')
    p.add_argument('--result', help='write the validated result here')
    p.add_argument('--lock', action='append', default=[], help='an extra lock file to hold (repeatable)')
    p.add_argument('--wait-seconds', type=int, default=0, help='keep probing busy locks this long before deferring')
    p.add_argument('--hold-dir', help='a directory whose fresh files mean the slot is taken (default <state>/hold.d)')
    p.add_argument('--hold-max-age-hours', type=float, default=HOLD_MAX_AGE_HOURS)
    return p


def tip_of(repo: Path, branch: str) -> str | None:
    for ref in (f'refs/heads/{branch}', f'refs/remotes/origin/{branch}'):
        try:
            return source.git(repo, 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}').decode().strip()
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
            continue
    return None


def main(argv: list[str], *, run=None, now_fn=datetime.now, sleep=time.sleep, clock=time.time) -> int:
    """RUN is the job runner (cachejob.run, given remote.run_job); tests give their own."""
    from . import remote
    args = parser().parse_args(argv)
    if not BRANCH.fullmatch(args.branch) or '..' in args.branch or args.branch.endswith(('/', '.lock')):
        remote.usage('--branch is not a branch name')
    if not 0 <= args.wait_seconds <= 3600 or not 0 < args.hold_max_age_hours <= 168:
        remote.usage('--wait-seconds is 0 to 3600 and --hold-max-age-hours is above 0 and at most 168')
    try:
        window = parse_between(args.between)
    except ValueError as error:
        remote.usage(str(error))
    conf = remote.job_settings()  # refused here, before the locks, the ledger and the export
    repo = Path(args.repo).resolve()
    commit = tip_of(repo, args.branch)
    if commit is None:
        remote.usage(f'--branch {args.branch} is not a branch in --repo')
    bound = remote.bound_project(repo, args.project)
    config, raw_config = remote.load_config(repo, commit, None)
    if config['project'] != bound:
        remote.usage(f'refused: {commit[:8]} says it is project {config["project"]}, but this repo is bound to {bound}')
    if 'cache' not in config:
        remote.usage('nightly is for a project that turned the cache on ([cache] in its .desktop-ci.toml)')
    required, required_sha = remote.load_required(args.require)
    if [p['name'] for p in config['checks']['phases']] != required['phases']:
        remote.usage('refused: the config\'s check phases differ from the required profile\'s ' + ', '.join(required['phases']))
    try:
        tree = source.git(repo, 'rev-parse', f'{commit}^{{tree}}').decode().strip()
    except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
        remote.usage('--branch has no readable tree')
    state = ledger_mod.state_dir()
    hold_dir = Path(args.hold_dir) if args.hold_dir else state / 'hold.d'
    seconds = config['limits']['job_seconds']
    base_row = {'project': bound, 'branch': args.branch, 'commit': commit, 'tree': tree}

    def finish(outcome: str, code: int, reason: str, **more) -> int:
        row = {**base_row, 'ts': ledger_mod.now(), 'outcome': outcome, 'exit': code, 'reason': reason, **more}
        record(state, bound, row)
        print(json.dumps(row, sort_keys=True))
        say(f'{outcome}: {reason}')
        return code

    locks = Locks(remote.lock_paths(args.lock))
    try:
        try:
            first = now_fn()
            deadline = window_deadline(first, window)
            if deadline is None:
                raise Deferred('outside the --between window')
            may_start(deadline, seconds + RESERVE_AFTER + EXPORT_ALLOWANCE, first, hold_dir, args.hold_max_age_hours, clock)
            take_locks(locks, args.wait_seconds, sleep, clock)
            may_start(deadline, seconds + RESERVE_AFTER + EXPORT_ALLOWANCE, now_fn(), hold_dir, args.hold_max_age_hours, clock)
        except Deferred as why:
            return finish('deferred', EXIT_DEFERRED, str(why))
        led = cachejob.ledger_for(config, bound)
        earlier = led.latest_same_tree(tree)  # before the run: the run's own green becomes the newest entry
        files = remote.load_guest_files()
        profile, hashes = remote.profile_for(files, config)
        with tempfile.TemporaryDirectory(prefix='desktop-nightly-') as scratch:
            result_file = args.result or str(Path(scratch) / 'result.json')
            job = argparse.Namespace(repo=str(repo), commit=commit, operation='checks', task=None, project=bound,
                                     require=args.require, config=None, result=result_file, lock=args.lock, force=True,
                                     nightly=True, no_cache=False)
            def gate() -> str | None:
                """Asked right before the job is sent, when the export is done: is there still room, and is the slot still ours?"""
                try:
                    may_start(deadline, seconds + RESERVE_AFTER, now_fn(), hold_dir, args.hold_max_age_hours, clock)
                except Deferred as why:
                    return str(why)
                return None

            report = (run or cachejob.run)(job, remote.run_job, (conf, repo, commit, config, raw_config, files,
                                                               profile, hashes, seconds, bound, required, required_sha),
                                           defer=True, gate=gate)
            if getattr(report, 'refused', None):
                return finish('deferred', EXIT_DEFERRED, report.refused, job_id=report.job_id)
            # The ledger is settled only after the result is trusted. Until then the forced job's `pending` marker stands
            # for an unknown outcome, and a result that cannot be verified leaves it there.
            if report.exit not in (EXIT_GREEN, EXIT_RED) or report.result is None:
                return finish('unavailable', EXIT_UNAVAILABLE, 'the desktop did not return a valid result',
                              job_id=report.job_id)
            verdict, _, message, _ = receipt.verify(['--receipt', result_file, '--require', args.require, '--project', bound,
                                                     '--commit', commit, '--repo', str(repo)])
            if verdict not in (EXIT_GREEN, EXIT_RED) or (verdict == EXIT_GREEN) != (report.exit == EXIT_GREEN):
                return finish('unavailable', EXIT_UNAVAILABLE, 'verify-receipt refused the result: ' + message[:100],
                              job_id=report.job_id)
            if getattr(report, 'settle_ledger', None):
                report.settle_ledger()
        counts = (report.result['metrics'].get('report_counts') or {}) if verdict == EXIT_GREEN else {}
        outcome, code, reason = compare(verdict == EXIT_GREEN, counts, earlier)
        if code == EXIT_DISAGREE:
            try:
                cachejob.ledger_for(config, bound).distrust(f'nightly {outcome}: {reason}')
            except (ledger_mod.LedgerError, OSError):
                say('the ledger could not be marked distrusted')
        code = finish(outcome, code, reason, job_id=report.job_id, compared_job=(earlier or {}).get('job_id'),
                      compared_cache=(earlier or {}).get('cache'))
        recording.save(conf, report.result)
        return code
    finally:
        locks.release()
