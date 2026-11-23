"""Is this result file a valid, green receipt for one commit? The one definition, versioned with the writer.

    desktop-ci verify-receipt --receipt FILE --require FILE --project NAME --commit SHA
                              [--repo DIR] [--operation checks|warm] [--max-carried N] [--schema 4] [--json]

A receipt is the validated result `desktop-ci run --require FILE` writes. A caller that gates a deploy or
a batch on it re-checks the file here, so a tool or guest that waved a thin or mismatched receipt through
still cannot make a green. Every check is mandatory; nothing is per project but the arguments.

--commit is a full 40-hex commit id and is mandatory: the receipt must name it, and its tree must be the
tree `git rev-parse <commit>^{tree}` gives in --repo (default: the current working directory).
--require is the trusted required profile the caller owns; the receipt must echo the SHA-256 of that file's
bytes (the pin) and meet its test floors. --operation is the kind of job the receipt must be for
(default checks).

Schema 4 (a job of a project that turned the Turbo cache on) adds `cache` and `carried`: the reports of test tasks the
cache served, which count with the reports the job ran. It is accepted ONLY for a cache-enabled job: the commit's
.desktop-ci.toml (read from --repo) has a [cache] table, or the caller says --schema 4. For any other commit a schema 4
receipt is refused as `schema`, as it always was. --max-carried N tightens the profile's `max_carried` (it never
loosens it); a carried report whose origin commit is older than a change to one of the profile's `force_full_paths`
is refused too, checked in --repo.

Exit status:

    0  valid and green
    1  valid but RED: a coherent receipt of this commit and profile whose checks failed
    2  usage error (bad arguments, or an unusable --require profile)
    3  invalid or unavailable: the receipt is not good evidence for this commit, or cannot be read

1 is kept apart from 3 on purpose: a caller that falls back to a local run on 3 must stop on a real red.
This command never remaps; a caller that ran the job itself and got runner exit 0 but verify-receipt 1
decides for itself what that means.

stderr always carries exactly one line, naming the cause. With --json, stdout carries one JSON object for
exits 0, 1 and 3: {"status": "green"|"red"|"invalid", "exit", "cause", "message", ...}. `cause` is null
when green, and otherwise one of a stable set (CAUSES), the first check that failed:

    schema            not a well-formed, complete schema 3 result (schema 4 for a cache-enabled job) of the
                      requested operation (every field the writer's validator checks), unreadable, or
                      self-contradicting (a red whose steps do not show it, repeated or misplaced steps)
    project_mismatch  the receipt is for another project
    commit_mismatch   the receipt is for another commit, or --commit is not a commit in --repo
    tree_mismatch     the receipt's tree is not the tree of --commit
    pin_mismatch      the receipt does not echo the SHA-256 of --require
    step_failed       a step failed: red (exit 1), or a "green" receipt that lists a failed step or failed
                      tasks (exit 3)
    missing_step      a mandatory step of a complete job is absent: the three leading source and toolchain steps, network-proof,
                      application-checks, source-identity or the closing tracked-source-unchanged
    census_floor      the test census is short of the profile, or inconsistent
    carried_refused   a schema 4 receipt carries more reports than the profile's max_carried or --max-carried
                      allows, or a carried report's origin commit is older than a change to a force_full_paths
                      path (or is not a commit in --repo)

A receipt is accepted (exit 0 or 1) only if `protocol.validate_result`, the writer's own validator, also
accepts it (writer_accepts); the checks above give the cause, that call is the authority. When --commit
has a usable .desktop-ci.toml, the steps must be exactly its `step_names` (a prefix for a red).

Argus (scripts/desktop-receipt.mjs checkReceipt) and MindHive (batch-gate.sh desktop_receipt_ok) each
re-implemented part of this; the union is checked here, in this order.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from . import config as project_config
from . import protocol
from . import source

EXIT_GREEN, EXIT_RED, EXIT_USAGE, EXIT_INVALID = 0, 1, 2, 3
CAUSES = ('commit_mismatch', 'tree_mismatch', 'pin_mismatch', 'project_mismatch',
          'missing_step', 'step_failed', 'census_floor', 'schema', 'carried_refused')
OPERATIONS = ('checks', 'warm')
PROG = 'desktop-ci verify-receipt'
MAX_PROFILE_BYTES = 65536


class Usage(Exception):
    """The caller's arguments or required profile are unusable (exit 2)."""


class Verdict(Exception):
    """The receipt is not green: carries the exit status, the cause and one line of why."""

    def __init__(self, exit_code: int, cause: str, message: str, **extra):
        assert cause in CAUSES
        super().__init__(message)
        self.exit_code, self.cause, self.message, self.extra = exit_code, cause, message, extra


def invalid(cause: str, message: str) -> Verdict:
    return Verdict(EXIT_INVALID, cause, message)


def clean(value: object, limit: int = 60) -> str:
    """A receipt value made safe to print on one line."""
    text = ''.join(c if ' ' <= c <= '~' else '?' for c in str(value))
    return text if len(text) <= limit else text[:limit] + '...'


def is_int(value: object, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def read_regular(path: str, limit: int, what: str, error) -> bytes:
    """The bytes of a regular file (never a symlink) of at most `limit` bytes, or error(message)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise error(f'{what} not found')
        if exc.errno == errno.ELOOP:
            raise error(f'{what} is not a regular file')
        raise error(f'cannot read {what}: {errno.errorcode.get(exc.errno, "error")}')
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise error(f'{what} is not a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise error(f'cannot read {what}: {errno.errorcode.get(exc.errno, "error")}')
    finally:
        os.close(fd)
    if len(raw) > limit:
        raise error(f'{what} is larger than {limit} bytes')
    return raw


def parse_json(raw: bytes, what: str, error) -> object:
    try:
        return json.loads(raw, object_pairs_hook=protocol._no_duplicates, parse_constant=protocol._invalid_constant)
    except (ValueError, UnicodeDecodeError, RecursionError, protocol.ResultError):
        raise error(f'{what} is not JSON (or repeats a key)')


def load_required(path: str) -> tuple[dict, str]:
    """The caller's trusted profile and the SHA-256 of its bytes (what a receipt must echo)."""
    raw = read_regular(path, MAX_PROFILE_BYTES, 'the required profile', Usage)
    try:
        profile = project_config.validate_required(parse_json(raw, 'the required profile', Usage))
    except project_config.ConfigError as exc:
        raise Usage(f'the required profile: {clean(exc, 120)}')
    if not profile['required_reports']:
        raise Usage('the required profile has no report floors')
    return profile, hashlib.sha256(raw).hexdigest()


def tree_of(repo: Path, commit: str) -> str:
    """The tree id of COMMIT in REPO, or a Verdict: a commit this checkout lacks cannot be matched."""
    try:
        peeled, tree = source.git(repo, 'rev-parse', f'{commit}^{{commit}}', f'{commit}^{{tree}}').decode().split()
    except (source.SnapshotError, OSError, subprocess.TimeoutExpired, ValueError):
        raise invalid('commit_mismatch', f'{commit[:12]} is not a commit in the repository, so its tree is unknown')
    if peeled != commit:
        raise invalid('commit_mismatch', f'{commit[:12]} is not a commit id')
    return tree


def repo_facts(repo: Path, commit: str) -> tuple[str, dict | None]:
    """(tree, config) of COMMIT in REPO: its tree id, and its parsed `.desktop-ci.toml` or None.

    `desktop-ci run` reads the config from the commit, so the steps a receipt of that commit lists are
    exactly `config.step_names(config, operation)`. A commit with no usable config (a job run with
    --config, say) leaves only the structural step check."""
    tree = tree_of(repo, commit)
    try:
        text = source.committed_file(repo, commit, project_config.CONFIG_FILE, project_config.MAX_CONFIG_BYTES)
        parsed = project_config.parse(text.decode('utf-8')) if text is not None else None
    except (project_config.ConfigError, source.SnapshotError, UnicodeDecodeError, OSError, subprocess.TimeoutExpired):
        parsed = None
    return tree, parsed


def census_failure(metrics: object, profile: dict) -> str | None:
    """Why the metrics fall short of the profile, or None.

    The union of Argus censusFailure and MindHive census_ok: the phases ran, the count is positive and
    reaches the floor, nothing failed or was skipped in a critical suite, and every report the profile
    names is there with enough tests."""
    if type(metrics) is not dict:
        return 'no test metrics'
    for phase in profile['phases']:
        if not is_int(metrics.get(f'{phase}_s')):
            return f'the {phase} phase left no timing'
    passed = metrics.get('tests_passed')
    if not is_int(passed):
        return 'no test count'
    if passed < profile['min_tests_passed']:
        return f'{passed} tests passed, the floor is {profile["min_tests_passed"]}'
    if not is_int(metrics.get('tests_failed')) or metrics['tests_failed'] != 0:
        return 'tests failed'
    if not is_int(metrics.get('critical_skipped')) or metrics['critical_skipped'] != 0:
        return 'a critical suite was skipped'
    if type(metrics.get('failed_tests')) is not list or metrics['failed_tests']:
        return 'failed tests are listed'
    counts = metrics.get('report_counts')
    if type(counts) is not dict:
        return 'no report manifest'
    if not all(is_int(n) for n in counts.values()) or sum(counts.values()) != passed:
        return 'the report manifest does not add up to the test count'
    if metrics.get('reports') != len(counts):
        return 'the report count disagrees with the manifest'
    for name, floor in profile['required_reports'].items():
        if not (is_int(counts.get(name)) and counts[name] >= floor):
            return f'report {clean(name, 80)} is missing or below its floor {floor}'
    return None


def carried_check(receipt: dict, *, commit: str, profile: dict, max_carried: int | None, repo: Path | None) -> None:
    """Raise carried_refused unless the reports a schema 4 receipt carried are within the limit and not stale.

    The limit is the tighter of the profile's `max_carried` and --max-carried. Staleness: for each distinct origin commit,
    a path in the profile's `force_full_paths` that differs between it and COMMIT means the carried report was made
    before a change to something the profile says always forces a full run. An origin this repository lacks cannot be
    compared and is refused. A tree diff, not ancestry: it needs no history, and equal trees are equal evidence."""
    carried = receipt['carried']
    limit = protocol.tightest_carried_limit(profile.get('max_carried'), max_carried)
    try:
        protocol.check_carried_limit(carried, limit)
    except protocol.ResultError:
        raise invalid('carried_refused', f'the receipt carries {len(carried)} reports, at most {limit} are allowed')
    paths = profile.get('force_full_paths')
    if not paths:
        return
    for origin in sorted({entry['origin_commit'] for entry in carried.values()}):
        try:
            source.git(repo, 'rev-parse', '--verify', '--quiet', f'{origin}^{{commit}}')
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
            raise invalid('carried_refused', 'a carried report names an origin commit this repository does not have')
        try:
            changed = source.git(repo, 'diff', '--name-only', '--no-renames', '-z', origin, commit, '--', *paths)
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
            raise invalid('carried_refused', 'a carried report\'s origin commit could not be compared with this commit')
        if changed:
            raise invalid('carried_refused', 'a carried report is older than a change to a forced path')


def writer_accepts(raw: bytes, receipt: dict, *, project: str, commit: str, tree: str, operation: str,
                   profile: dict, pin: str, names: list[str], schema: int = 3, unit: dict | None = None) -> None:
    """Run the writer's own validator, `protocol.validate_result`, on the receipt; raise Verdict if it refuses.

    The controller calls the same function on a job it just ran, so a receipt cannot be accepted here that
    the writer would refuse. What the caller supplies is matched for real (project, commit, tree, pin,
    operation, the step list); the job's own identity (id, nonce, lock and profile hashes, runner) is
    only echoed back, since a result file is all we have of it."""
    expected = {name: receipt[name] for name in protocol.IDENTITIES}
    expected.update(commit=commit, tree=tree, operation=operation, step_names=names, census_required=True,
                    project=project, required=profile, required_sha256=pin)
    if schema == 4:  # the verifier cannot know whether the controller forced the job, so it takes the receipt's word
        expected.update(schema=4, force=receipt['cache'] == 'forced')
    if unit:  # the limits the receipt names; check_receipt has already held them to the commit's config
        expected['unit'] = unit
    try:
        protocol.validate_result(raw, expected, 0)
    except protocol.ResultError as exc:
        raise invalid('schema', f'the writer\'s validator refuses the receipt ({exc})')


def check_receipt(receipt: object, *, project: str, commit: str, tree: str, operation: str,
                  profile: dict, pin: str, raw: bytes, config: dict | None = None, cache_job: bool = False,
                  max_carried: int | None = None, repo: Path | None = None) -> dict:
    """The one definition. Returns a summary of a green receipt; raises Verdict otherwise.

    `raw` is the receipt file's bytes. `config` is the commit's parsed `.desktop-ci.toml` when it has
    one: the steps must then be exactly the list `step_names` gives for it (a prefix for a red).

    CACHE_JOB says the job may be a schema 4 one (the commit's config has `[cache]`, or the caller said so); without
    it a schema 4 receipt fails the schema 3 shape check below, exactly as it always did."""
    # Every field is the writer's kind of field before any of it is believed: a red may carry a thin
    # census, never a malformed one. Zero steps is left to the step check below.
    schema = 4 if cache_job and type(receipt) is dict and type(receipt.get('schema')) is int and receipt['schema'] == 4 else 3
    try:
        protocol.validate_shape(receipt, min_steps=0, schema=schema)
    except protocol.ResultError as exc:
        raise invalid('schema', f'the receipt is not a well-formed schema {schema} result ({exc})')
    echo = receipt['required_sha256']
    if receipt['operation'] != operation:
        raise invalid('schema', f'the receipt is for operation {clean(receipt["operation"])}, not {operation}')
    if receipt['project'] != project:
        raise invalid('project_mismatch', f'the receipt is for project {clean(receipt["project"], 40)}')
    if receipt['commit'] != commit:
        raise invalid('commit_mismatch', f'the receipt is for commit {receipt["commit"][:12]}, not {commit[:12]}')
    if receipt['tree'] != tree:
        raise invalid('tree_mismatch', f'the receipt is for tree {receipt["tree"][:12]}, not the commit\'s {tree[:12]}')
    if echo != pin:
        raise invalid('pin_mismatch', 'the receipt was not checked against this required profile')
    steps = receipt['steps']
    names = [s['name'] for s in steps]
    failed = [s['name'] for s in steps if s['exit_code'] != 0]
    expected_steps = project_config.step_names(config, operation) if config else None
    unit = receipt['metrics'].get('unit')
    if config is not None and unit != (project_config.unit_limits(config) or None):
        raise invalid('schema', 'the receipt\'s unit limits are not the ones this commit\'s config asks for')
    judged = dict(project=project, commit=commit, tree=tree, operation=operation, profile=profile, pin=pin, schema=schema,
                  unit=unit)
    if receipt['exit_code'] != 0:
        # A red is only a red when it is coherent: fail-fast, so the one failed step is the last and
        # carries the exit status, after steps in the order the writer runs them (a prefix of the list).
        if not steps or failed != [names[-1]] or steps[-1]['exit_code'] != receipt['exit_code']:
            raise invalid('schema', 'the receipt is red but its steps do not show the failure')
        problem = project_config.step_order_problem(names, operation, complete=False)
        if problem:
            raise invalid('schema', f'the receipt\'s steps are not a job\'s: {problem[1]}')
        if expected_steps is not None and names != expected_steps[:len(names)]:
            raise invalid('schema', 'the receipt\'s steps are not a prefix of this commit\'s job')
        writer_accepts(raw, receipt, names=expected_steps or names, **judged)
        raise Verdict(EXIT_RED, 'step_failed', f'step {clean(names[-1], 64)} exited {receipt["exit_code"]}',
                      failed_step=clean(names[-1], 64), failed_tasks=receipt['failed_tasks'])
    if failed:
        raise invalid('step_failed', f'the receipt is green but step {clean(failed[0], 64)} failed')
    if receipt['failed_tasks']:
        raise invalid('step_failed', 'the receipt is green but lists failed tasks')
    if not steps:
        raise invalid('missing_step', 'the receipt has no steps')
    problem = project_config.step_order_problem(names, operation, complete=True)
    if problem:
        raise invalid('missing_step' if problem[0] == 'missing' else 'schema', problem[1])
    if expected_steps is not None and names != expected_steps:
        absent = [n for n in expected_steps if n not in names]
        raise invalid('missing_step' if absent else 'schema',
                      f'the receipt lacks the {absent[0]} step' if absent else 'the receipt\'s steps are not this commit\'s job')
    shortfall = census_failure(receipt['metrics'], profile)
    if shortfall:
        raise invalid('census_floor', f'the test census is short: {shortfall}')
    try:
        protocol.validate_green_census(receipt['metrics'], profile)  # the writer's rules, not a copy
    except protocol.ResultError as exc:
        raise invalid('census_floor', f'the test census is short: {exc}')
    if schema == 4:
        carried_check(receipt, commit=commit, profile=profile, max_carried=max_carried, repo=repo)
    writer_accepts(raw, receipt, names=expected_steps or names, **judged)
    summary = {'job_id': receipt['job_id'], 'tests_passed': receipt['metrics']['tests_passed'],
               'duration_ms': receipt['duration_ms']}
    if schema == 4:
        summary.update(cache=receipt['cache'], carried=len(receipt['carried']))
    return summary


def parser() -> argparse.ArgumentParser:
    def one_line_error(message: str):
        raise Usage(message)

    p = argparse.ArgumentParser(prog=PROG, add_help=False, allow_abbrev=False)
    p.error = one_line_error  # argparse prints several lines; this command always prints one
    p.add_argument('--receipt', required=True, help='the result file `desktop-ci run --result` wrote')
    p.add_argument('--require', required=True, help='the trusted required profile the receipt must meet and echo')
    p.add_argument('--project', required=True)
    p.add_argument('--commit', required=True, help='full 40-hex commit id the receipt must be for')
    p.add_argument('--repo', default='.', help='git checkout that has the commit (default: the current directory)')
    p.add_argument('--operation', default='checks', choices=OPERATIONS)
    p.add_argument('--max-carried', default=None, help='at most N carried reports (tightens the profile, never loosens it)')
    p.add_argument('--schema', default=None, help='4: the job was a cache job even if the commit has no [cache] table')
    p.add_argument('--json', action='store_true')
    return p


def verify(argv: list[str]) -> tuple[int, str | None, str, dict]:
    """(exit, cause, message, extra) for the arguments; raises Usage for a usage error."""
    args = parser().parse_args(argv)
    if not (project_config.PROJECT.fullmatch(args.project) and len(args.project) <= project_config.MAX_PROJECT):
        raise Usage('--project is not a valid project name')
    if not protocol.HEX40.fullmatch(args.commit):
        raise Usage('--commit must be a full 40-hex commit id')
    max_carried = None
    if args.max_carried is not None:
        if not (args.max_carried.isascii() and args.max_carried.isdigit() and int(args.max_carried) <= protocol.MAX_REPORTS):
            raise Usage(f'--max-carried must be a whole number from 0 to {protocol.MAX_REPORTS}')
        max_carried = int(args.max_carried)
    if args.schema is not None and args.schema != '4':
        raise Usage('--schema, when given, must be 4')
    profile, pin = load_required(args.require)
    extra = {'project': args.project, 'commit': args.commit, 'operation': args.operation}
    try:
        raw = read_regular(args.receipt, protocol.MAX_RESULT_BYTES, 'the receipt', lambda m: invalid('schema', m))
        receipt = parse_json(raw, 'the receipt', lambda m: invalid('schema', m))
        tree, config = repo_facts(Path(args.repo), args.commit)
        extra['tree'] = tree
        summary = check_receipt(receipt, project=args.project, commit=args.commit, tree=tree, raw=raw,
                                operation=args.operation, profile=profile, pin=pin, config=config,
                                cache_job=(config is not None and 'cache' in config) or args.schema == '4',
                                max_carried=max_carried, repo=Path(args.repo))
    except Verdict as verdict:
        return verdict.exit_code, verdict.cause, verdict.message, {**extra, **verdict.extra}
    extra.update(summary)
    return EXIT_GREEN, None, f'{args.project} {args.commit[:12]} job {summary["job_id"][:8]}, {summary["tests_passed"]} tests', extra


def main(argv: list[str]) -> int:
    if '--help' in argv or '-h' in argv:
        print(__doc__)
        return EXIT_GREEN
    as_json = '--json' in argv
    try:
        code, cause, message, extra = verify(argv)
    except Usage as exc:
        print(f'{PROG}: usage: {clean(exc, 200)}', file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:  # a verdict reader must never crash into a half-defined exit status
        code, cause, message, extra = EXIT_INVALID, 'schema', f'unexpected {type(exc).__name__} while checking', {}
    status = {EXIT_GREEN: 'green', EXIT_RED: 'red'}.get(code, 'invalid')
    if code == EXIT_GREEN:
        print(f'{PROG}: green: {message}', file=sys.stderr)
    else:
        print(f'{PROG}: {status} ({cause}): {message}' if code == EXIT_RED else f'{PROG}: {cause}: {message}',
              file=sys.stderr)
    if as_json:
        print(json.dumps({'status': status, 'exit': code, 'cause': cause, 'message': message, **extra}, sort_keys=True))
    return code
