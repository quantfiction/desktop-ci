#!/usr/bin/env python3
"""Fail-closed validation for data-only desktop check results.

A transport exit of zero means a complete report was delivered, not that
checks passed. The validated report's exit_code is the check outcome. This
module never writes an authoritative gate row or accepts build artifacts.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .config import UNIT_BOUNDS

MAX_RESULT_BYTES = 65536
MAX_DURATION_MS = 2 * 60 * 60 * 1000
IDENTITIES = {'job_id', 'nonce', 'commit', 'tree', 'lock_sha256',
              'profile_sha256', 'operation', 'runner_id'}
RESULT_FIELDS = IDENTITIES | {'schema', 'status', 'exit_code', 'duration_ms', 'steps',
                              'failed_tasks', 'metrics', 'project', 'required_sha256'}
EXPECTED_FIELDS = IDENTITIES | {'step_names', 'census_required', 'project', 'required', 'required_sha256'}
SCHEMA = 3
# Schema 4 is a result that says how the Turbo cache served the job. It exists only for a job that was asked to use
# the cache or to be forced; every other job is schema 3, exactly as before. The controller says which it expects.
SCHEMA_CACHE = 4
SCHEMAS = (SCHEMA, SCHEMA_CACHE)
RESULT_FIELDS_CACHE = RESULT_FIELDS | {'cache', 'carried'}
EXPECTED_OPTIONAL = {'schema', 'force', 'nightly', 'unit'}  # absent means schema 3, no force, no nightly and the default unit
CACHE_MODES = ('used', 'forced', 'unavailable')
HEX16 = re.compile(r'[0-9a-f]{16}')
# Census fields every report carries; full-check operations must prove a
# positive, failure-free test discovery before the controller calls them green.
COUNT_FIELDS = ('tests_passed', 'tests_failed', 'tests_pending', 'critical_skipped',
                'reports', 'cache_hits', 'cache_misses')
PHASE_FIELDS = ('lint_s', 'typecheck_s', 'test_s')
METRIC_FIELDS = set(COUNT_FIELDS) | set(PHASE_FIELDS) | {'failed_tests', 'report_counts'}
# Present only when the job's Turbo run summaries could be read; a result without it is as valid as ever.
OPTIONAL_METRIC_FIELDS = {'task_times', 'unit'}  # `unit`: the CPU and memory ceilings a job asked for, present only then
MAX_TASK_TIMES = 128
TASK_CACHE_STATUSES = ('HIT', 'MISS')
MAX_REPORTS = 64
MAX_STEPS = 16  # also the most step names a controller may request
REPORT_NAME = re.compile(r'[A-Za-z0-9@+._#:-]{1,200}\.json')
PROJECT = re.compile(r'[a-z][a-z0-9]*(-[a-z0-9]+)*')
FULL_CHECK_OPERATIONS = ('checks', 'warm')
MAX_FAILED_TESTS = 50
MAX_FAILED_TEST_CHARS = 300
PRINTABLE = re.compile(r'[ -~]+')
HEX40 = re.compile(r'[0-9a-f]{40}')
HEX64 = re.compile(r'[0-9a-f]{64}')
JOB_ID = re.compile(r'[0-9a-f]{32}')
RUNNER_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
STEP_NAME = re.compile(r'[a-z][a-z0-9_-]{0,63}')
TASK_ID = re.compile(r'[a-zA-Z0-9@_.:/#-]{1,160}')


class ResultError(Exception):
    """A response is not a complete result for the requested job."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ResultError('Duplicate response field')
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ResultError('Non-finite JSON number')


def _identity(value: dict[str, Any]) -> None:
    patterns = {'job_id': JOB_ID, 'nonce': HEX64, 'commit': HEX40, 'tree': HEX40,
                'lock_sha256': HEX64, 'profile_sha256': HEX64, 'runner_id': RUNNER_ID}
    for name, pattern in patterns.items():
        if type(value.get(name)) is not str or not pattern.fullmatch(value[name]):
            raise ResultError(f'Invalid {name} identity')
    if value.get('operation') not in ('smoke', 'checks', 'bisect', 'warm'):
        raise ResultError('Invalid operation')


def _integer(value: Any, minimum: int, maximum: int, name: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ResultError(f'Invalid {name}')


def _report_counts(value: Any) -> None:
    if value is None:
        return
    if type(value) is not dict or len(value) > MAX_REPORTS:
        raise ResultError('Invalid report counts')
    for name, passed in value.items():
        if type(name) is not str or not REPORT_NAME.fullmatch(name):
            raise ResultError('Invalid report name')
        _integer(passed, 0, 10_000_000, 'report count')


def _task_times(value: Any) -> None:
    """The optional per-task timing list: at most MAX_TASK_TIMES of {task, cache, seconds, exit_code}, each task once."""
    if type(value) is not list or len(value) > MAX_TASK_TIMES:
        raise ResultError('Invalid task time list')
    seen = set()
    for entry in value:
        if type(entry) is not dict or set(entry) != {'task', 'cache', 'seconds', 'exit_code'}:
            raise ResultError('Invalid task time fields')
        if type(entry['task']) is not str or not TASK_ID.fullmatch(entry['task']) or entry['task'] in seen:
            raise ResultError('Invalid task time identity')
        seen.add(entry['task'])
        if entry['cache'] not in TASK_CACHE_STATUSES:
            raise ResultError('Invalid task cache status')
        _integer(entry['seconds'], 0, MAX_DURATION_MS // 1000, 'task seconds')
        if entry['exit_code'] is not None:
            _integer(entry['exit_code'], 0, 255, 'task exit code')


def _unit(value: Any) -> None:
    """The optional `unit` metric: only the ceilings the job asked for, each an integer inside the config's bounds."""
    if type(value) is not dict or not value or not set(value) <= set(UNIT_BOUNDS):
        raise ResultError('Invalid unit limits')
    for name, setting in value.items():
        _integer(setting, *UNIT_BOUNDS[name], 'unit limit')


def _cache_fields(value: dict[str, Any]) -> None:
    """The schema 4 fields. `cache` is one of three words. `carried` is `{report: {hash, origin_job, origin_commit}}`:
    the test reports a cache hit stood in for. Only a green job that used the cache carries anything, and only
    reports that are in `report_counts` (so they count toward every floor like a report the job ran)."""
    if type(value['cache']) is not str or value['cache'] not in CACHE_MODES:
        raise ResultError('Invalid cache mode')
    carried = value['carried']
    if type(carried) is not dict or len(carried) > MAX_REPORTS:
        raise ResultError('Invalid carried reports')
    if carried and (value['cache'] != 'used' or value['exit_code'] != 0):
        raise ResultError('Invalid carried reports')
    counts = value['metrics']['report_counts'] or {}
    for name, origin in carried.items():
        if type(name) is not str or not REPORT_NAME.fullmatch(name) or name not in counts:
            raise ResultError('Invalid carried reports')
        if type(origin) is not dict or set(origin) != {'hash', 'origin_job', 'origin_commit'}:
            raise ResultError('Invalid carried reports')
        for field, pattern in (('hash', HEX16), ('origin_job', JOB_ID), ('origin_commit', HEX40)):
            if type(origin[field]) is not str or not pattern.fullmatch(origin[field]):
                raise ResultError('Invalid carried reports')


def check_carried_limit(carried: dict[str, Any], limit: int | None) -> None:
    """The one definition of `max_carried`: no more carried reports than LIMIT (None is no limit, 0 is none).
    The controller applies it to a job it just ran, `desktop-ci verify-receipt` to a receipt read later."""
    if limit is None:
        return
    if type(limit) is not int or limit < 0:
        raise ResultError('Invalid carried report limit')
    if len(carried) > limit:
        raise ResultError('Too many carried reports')


def tightest_carried_limit(*limits: int | None) -> int | None:
    """The smaller of the limits that are set: a caller may tighten the profile's bound, never loosen it."""
    named = [limit for limit in limits if limit is not None]
    return min(named) if named else None


def _required_evidence(value: dict[str, Any], required: dict[str, Any]) -> None:
    """What the caller's trusted profile demands of a green full check."""
    counts = value['report_counts']
    if counts is None or value['reports'] != len(counts) or value['tests_passed'] != sum(counts.values()):
        raise ResultError('Green full checks lack a consistent report manifest')
    if value['tests_passed'] < required['min_tests_passed']:
        raise ResultError('Green full checks ran fewer tests than the required profile')
    for name, floor in required['required_reports'].items():
        if name not in counts or counts[name] < floor:
            raise ResultError('Green full checks lack a required test report')


def _metrics_shape(value: Any) -> None:
    """The metric fields' types and bounds. Whether the census is enough is `_metrics`'s question."""
    if type(value) is not dict or not METRIC_FIELDS <= set(value) <= METRIC_FIELDS | OPTIONAL_METRIC_FIELDS:
        raise ResultError('Invalid metric fields')
    for name in COUNT_FIELDS:
        if value[name] is not None:
            _integer(value[name], 0, 10_000_000, name)
    for name in PHASE_FIELDS:
        if value[name] is not None:
            _integer(value[name], 0, MAX_DURATION_MS // 1000, name)
    failed = value['failed_tests']
    if type(failed) is not list or len(failed) > MAX_FAILED_TESTS:
        raise ResultError('Invalid failed test list')
    if any(type(name) is not str or not 0 < len(name) <= MAX_FAILED_TEST_CHARS
           or not PRINTABLE.fullmatch(name) for name in failed):
        raise ResultError('Invalid failed test name')
    _report_counts(value['report_counts'])
    if 'task_times' in value:
        _task_times(value['task_times'])
    if 'unit' in value:
        _unit(value['unit'])


def validate_green_census(value: dict[str, Any], required: dict[str, Any] | None = None) -> None:
    """What a green full check's metrics must prove: every phase timed and the first five counts present
    (an integer, so `tests_pending` too), a positive and failure-free census and, with a trusted profile,
    its floors. The one definition: `validate_result` applies it to a job the controller ran, and
    `desktop-ci verify-receipt` to a result file read later. Metrics are already shaped (`_metrics_shape`)."""
    if any(type(value[name]) is not int for name in PHASE_FIELDS + COUNT_FIELDS[:5]):
        raise ResultError('Green full checks omitted a phase or test census')
    if (value['tests_passed'] == 0 or value['tests_failed'] or value['critical_skipped']
            or value['reports'] == 0 or value['failed_tests']):
        raise ResultError('Green full checks lack a positive, failure-free test census')
    if required:
        _required_evidence(value, required)


def _metrics(value: Any, operation: str, green: bool, census_required: bool,
             required: dict[str, Any] | None = None) -> None:
    _metrics_shape(value)
    if green and (census_required or required) and operation in FULL_CHECK_OPERATIONS:
        validate_green_census(value, required)


def validate_shape(value: Any, min_steps: int = 1, schema: int = SCHEMA) -> None:
    """Every field of a parsed result is present, of the right type and within bounds.

    SCHEMA is the one the caller accepts: 3 (the default, and all that `desktop-ci verify-receipt` accepts until it
    learns schema 4) or 4, which has the two extra fields `cache` and `carried`. A result of the other schema is
    refused: schema 3 fields under schema 4 and the reverse are both 'Unexpected response fields'.

    No judgement of the outcome (green, red, which steps ran, whether the census suffices) and no match
    against a request: `validate_result` adds those for the controller, and `desktop-ci verify-receipt`
    adds its own for a result file read later. Both start here, so neither can accept a field the
    writer would refuse."""
    if schema not in SCHEMAS:
        raise ResultError('Unsupported or incomplete response')
    if type(value) is not dict or set(value) != (RESULT_FIELDS if schema == SCHEMA else RESULT_FIELDS_CACHE):
        raise ResultError('Unexpected response fields')
    if type(value['schema']) is not int or value['schema'] != schema or value['status'] != 'complete':
        raise ResultError('Unsupported or incomplete response')
    _identity(value)
    echo = value['required_sha256']
    if type(value['project']) is not str or not (echo is None or (type(echo) is str and HEX64.fullmatch(echo))):
        raise ResultError('Invalid project or required profile echo')
    _integer(value['exit_code'], 0, 255, 'check exit code')
    _integer(value['duration_ms'], 0, MAX_DURATION_MS, 'duration')
    steps = value['steps']
    if type(steps) is not list or not min_steps <= len(steps) <= MAX_STEPS:
        raise ResultError('Missing or excessive step results')
    for step in steps:
        if type(step) is not dict or set(step) != {'name', 'exit_code', 'duration_ms'}:
            raise ResultError('Invalid step result fields')
        if type(step['name']) is not str or not STEP_NAME.fullmatch(step['name']):
            raise ResultError('Invalid step name')
        _integer(step['exit_code'], 0, 255, 'step exit code')
        _integer(step['duration_ms'], 0, MAX_DURATION_MS, 'step duration')
    failed = value['failed_tasks']
    if type(failed) is not list or len(failed) > 128:
        raise ResultError('Invalid failed task list')
    if any(type(task) is not str or not TASK_ID.fullmatch(task) for task in failed):
        raise ResultError('Invalid failed task identity')
    if len(set(failed)) != len(failed):
        raise ResultError('Duplicate failed task identity')
    _metrics_shape(value['metrics'])
    if schema == SCHEMA_CACHE:
        _cache_fields(value)


def validate_result(raw: bytes, expected: dict[str, Any], transport_exit: int) -> dict[str, Any]:
    """Validate an exact request/result association; return green OR red data.

    expected contains the eight identity fields, the caller-bound project,
    ordered step_names, census_required (whether a green full-check run must
    prove a positive, failure-free test census) and required, the caller's
    trusted required profile (or None) with required_sha256, the hash of its
    file; the result must echo both. A required profile adds a minimum test
    count and the report manifest to what green must prove. Red
    jobs may stop after the first failing step; zero requires every step.
    expected may also carry `schema` (3, the default, or 4) and `force` (a bool, schema 4 only): a schema 4 result
    must come back `cache: "forced"` exactly when the job was forced, `nightly` (exactly true, schema 4 and force
    only; the result does not echo it), `unit` (the CPU and memory ceilings the job asked for: the result's
    `metrics.unit` must equal it, and be absent when it is), and a profile's `max_carried` bounds
    how many reports it carries.
    Error messages never echo arbitrary result values or log contents.
    """
    if type(transport_exit) is not int or transport_exit != 0:
        raise ResultError('Remote transport did not complete successfully')
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_RESULT_BYTES:
        raise ResultError('Empty or oversized response')
    if type(expected) is not dict or not EXPECTED_FIELDS <= set(expected) <= EXPECTED_FIELDS | EXPECTED_OPTIONAL:
        raise ResultError('Invalid controller expectation')
    schema = expected.get('schema', SCHEMA)
    if type(schema) is not int or schema not in SCHEMAS or (
            'force' in expected and (type(expected['force']) is not bool or schema != SCHEMA_CACHE)
            or 'nightly' in expected and (expected['nightly'] is not True or schema != SCHEMA_CACHE
                                          or expected.get('force') is not True)):
        raise ResultError('Invalid controller expectation')
    if 'unit' in expected:
        try:
            _unit(expected['unit'])
        except ResultError:
            raise ResultError('Invalid controller expectation') from None
    _identity(expected)
    required = expected['required']
    if (type(expected['census_required']) is not bool or type(expected['project']) is not str
            or not PROJECT.fullmatch(expected['project'])
            or (required is None) != (expected['required_sha256'] is None)
            or (required is not None and (type(required) is not dict
                                          or type(expected['required_sha256']) is not str
                                          or not HEX64.fullmatch(expected['required_sha256'])))):
        raise ResultError('Invalid controller expectation')
    names = expected['step_names']
    if type(names) is not list or not 1 <= len(names) <= MAX_STEPS:
        raise ResultError('Invalid requested steps')
    if any(type(name) is not str or not STEP_NAME.fullmatch(name) for name in names):
        raise ResultError('Invalid requested step name')
    if len(set(names)) != len(names):
        raise ResultError('Duplicate requested steps')
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_invalid_constant)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise ResultError('Malformed response') from exc
    validate_shape(value, schema=schema)
    if schema == SCHEMA_CACHE and (value['cache'] == 'forced') != expected.get('force', False):
        raise ResultError('Response cache mode does not match the request')
    if any(value[name] != expected[name] for name in IDENTITIES | {'project', 'required_sha256'}):
        raise ResultError('Response does not match the selected job identity')
    if value['metrics'].get('unit') != expected.get('unit'):
        raise ResultError('Response unit limits do not match the request')
    steps = value['steps']
    if len(steps) > len(names):
        raise ResultError('Missing or excessive step results')
    for index, step in enumerate(steps):
        if step['name'] != names[index]:
            raise ResultError('Step order or identity mismatch')
        if index < len(steps) - 1 and step['exit_code'] != 0:
            raise ResultError('Steps continued after a fail-fast failure')
    failed = value['failed_tasks']
    if value['exit_code'] == 0:
        if len(steps) != len(names) or any(step['exit_code'] != 0 for step in steps) or failed:
            raise ResultError('Green response omitted or failed a required check')
    elif steps[-1]['exit_code'] != value['exit_code']:
        raise ResultError('Red outcome does not match the failing step')
    if schema == SCHEMA_CACHE and required:
        check_carried_limit(value['carried'], required.get('max_carried'))
    _metrics(value['metrics'], value['operation'], value['exit_code'] == 0,
             expected['census_required'], required)
    return value
