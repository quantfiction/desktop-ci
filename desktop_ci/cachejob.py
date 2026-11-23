"""The controller side of a job of a project that turned the cache on: the ledger work around one job.

`remote.run_locked` hands a cache job here after it holds the machine locks, so everything below is one critical section
under them: read the ledger, decide whether the job must re-execute everything (forced), write the `pending` marker if it
must, run the job, read what the guest said about its promote, and settle the ledger. None of it runs for a project
without a `[cache]` table. A ledger problem after the job never changes the job's exit code or its result; a forced job
that cannot leave its `pending` marker is not run at all (see ledger.py for why).
"""
from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass
from typing import Callable

from . import config as project_config
from . import ledger as ledger_mod
from . import protocol

EXIT_GREEN, EXIT_RED, EXIT_UNAVAILABLE = 0, 1, 3
PROMOTE_PREFIX = 'CI_DESKTOP_PROMOTE: '
# What a required profile must state before a job may carry: each is optional in a profile (an old one normalizes as it
# did), and the ledger reads an absent one as "no limit", so a profile written before the cache would let every job carry
# with nothing that forces it. Such a profile still runs a cache job, always forced.
CARRY_BOUNDS = ('force_full_paths', 'max_carried', 'max_unforced_age_hours', 'max_unforced_greens')


def unbounded(required: dict | None) -> list[str]:
    """The carry bounds REQUIRED does not state (all of them for a job with no profile)."""
    return [name for name in CARRY_BOUNDS if name not in (required or {})]


def say(message: str) -> None:
    print(f'[desktop] {message}', file=sys.stderr, flush=True)


@dataclass
class JobReport:
    exit: int
    job_id: str
    forced: bool
    reason: str | None
    result: dict | None
    promote: bool | None
    outcome: str
    refused: str | None = None  # why the job was not dispatched at all (the caller's gate said no)
    settle_ledger: Callable[[], None] | None = None  # when the caller asked to settle later: call it once the result is trusted


def parse_promote(lines: list[str], job_id: str) -> bool | None:
    """Whether the guest confirmed its promote: exactly one `CI_DESKTOP_PROMOTE` line, for this job, with a real bool.
    Anything else (none, two, another job, a non-bool, junk) is unconfirmed, which is the safe reading."""
    found = [line[len(PROMOTE_PREFIX):] for line in lines if line.startswith(PROMOTE_PREFIX)]
    if len(found) != 1:
        return None
    try:
        body = json.loads(found[0], object_pairs_hook=protocol._no_duplicates, parse_constant=protocol._invalid_constant)
    except (ValueError, RecursionError, protocol.ResultError):
        return None
    if type(body) is not dict or set(body) != {'job_id', 'ok'} or body['job_id'] != job_id or type(body['ok']) is not bool:
        return None
    return body['ok']


class Tracker:
    """What `remote.run_job` tells the ledger work: the job's id and mode up front, its validated result and promote after."""

    def __init__(self, job_id: str, forced: bool, gate=None):
        self.job_id, self.forced = job_id, forced
        self.gate = gate  # called right before dispatch; a reason it returns means the job is not sent
        self.refused: str | None = None
        self.result: dict | None = None
        self.promote: bool | None = None

    def record(self, result: dict, lines: list[str]) -> None:
        self.result = result
        self.promote = parse_promote(lines, self.job_id)


def ledger_for(config: dict, project: str, state=None) -> ledger_mod.Ledger:
    """PROJECT's ledger for CONFIG's toolchain, in the state directory (default: the one `desktop.lock` is in)."""
    return ledger_mod.Ledger(project, project_config.cache_identity(project, config['toolchain']['pins'],
                                                                     config['cache']['turbo']), state)


def green_of(result: dict) -> dict:
    metrics = result['metrics']
    return ledger_mod.green_record(commit=result['commit'], tree=result['tree'], job_id=result['job_id'],
                                  cache=result['cache'], tests_passed=metrics['tests_passed'] or 0,
                                  report_counts=metrics['report_counts'] or {})


def run(args, run_job, context: tuple, *, defer: bool = False, gate=None) -> JobReport:
    """One cache job under the locks. RUN_JOB is `remote.run_job`; CONTEXT is the arguments `run_locked` was given after ARGS.

    DEFER leaves the ledger unsettled and puts the settlement in the report's `settle_ledger`: a caller that has more to
    check before it trusts the result (the nightly runs `verify-receipt`) calls it only then, and otherwise leaves a forced
    job's `pending` marker as it is, which is the unknown outcome. GATE is asked right before dispatch (see Tracker)."""
    (conf, repo, commit, config, raw_config, files, profile, hashes, seconds, bound, required, required_sha) = context
    job_id = uuid.uuid4().hex
    full = args.operation in protocol.FULL_CHECK_OPERATIONS
    forced, reason, led = False, None, None
    if full:
        led = ledger_for(config, bound)
        profile_paths = (required or {}).get('force_full_paths') or []
        decision = led.decide(ledger_mod.GitProbe(repo, list(profile_paths)), commit,
                              max_carried=(required or {}).get('max_carried'), requested=bool(getattr(args, 'force', False)),
                              max_unforced_age_hours=(required or {}).get('max_unforced_age_hours'),
                              max_unforced_greens=(required or {}).get('max_unforced_greens'))
        forced, reason = decision.forced, decision.reason
        missing = unbounded(required)
        if missing and not forced:
            forced, reason = True, 'the required profile is not cache-safe: it does not state ' + ', '.join(missing)
        say(f'forced: {reason}' if forced else f'cache: carry allowed (base {decision.base[:8]})')
        try:
            led.begin(job_id, commit, forced)
        except ledger_mod.LedgerError as error:
            say(f'job {job_id[:8]}: {error}; a forced job is not run without its ledger marker')
            return JobReport(EXIT_UNAVAILABLE, job_id, forced, reason, None, None, ledger_mod.UNKNOWN)
    tracker = Tracker(job_id, forced, gate)
    # An exception here (the controller interrupted) leaves a forced job's `pending` marker as it is: the unknown outcome.
    code = run_job(args, conf, repo, commit, config, raw_config, files, profile, hashes, seconds, bound, required,
                   required_sha, tracker)
    outcome = ledger_mod.UNKNOWN
    if tracker.refused:
        outcome = ledger_mod.RED  # never dispatched: nothing ran, nothing was promoted, a forced job's marker is withdrawn
    elif code == EXIT_RED and tracker.result is not None:
        outcome = ledger_mod.RED
    elif code == EXIT_GREEN and tracker.result is not None:
        outcome = ledger_mod.GREEN_CONFIRMED if tracker.promote is True else ledger_mod.GREEN_UNCONFIRMED
    def settle_ledger() -> None:
        settle(led, outcome, forced, job_id, tracker.result)  # a no-op for a job with no ledger (bisect)

    if defer and not tracker.refused:
        return JobReport(code, job_id, forced, reason, tracker.result, tracker.promote, outcome, None, settle_ledger)
    settle_ledger()
    return JobReport(code, job_id, forced, reason, tracker.result, tracker.promote, outcome, tracker.refused)


def settle(led, outcome: str, forced: bool, job_id: str, result: dict | None) -> None:
    """Record the end of a job. A ledger failure here is told and ignored: it never changes the job's exit or result."""
    if led is None:
        return
    try:
        green = green_of(result) if outcome == ledger_mod.GREEN_CONFIRMED else None
        led.settle(outcome, forced=forced, job_id=job_id, green=green)
    except (ledger_mod.LedgerError, OSError, KeyError, TypeError) as error:
        say(f'job {job_id[:8]}: the ledger was not updated ({type(error).__name__})')
