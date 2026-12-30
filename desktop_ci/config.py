"""The per-project `.desktop-ci.toml` contract: parse, validate, normalize.

Shared by the controller and the guest worker (shipped to the guest as
ci_config.py), so both compute the same step list from the same data. The
controller parses TOML and sends the normalized dict; the worker validates
that dict again and never trusts it more than the controller's own check.

Everything here is data validation. Nothing runs a command.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from typing import Any

try:  # the guest ships this file alone; tomllib is only needed to parse TOML
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

CONFIG_FILE = '.desktop-ci.toml'
VERSION = 1
MAX_CONFIG_BYTES = 32768
OPERATIONS = ('checks', 'warm', 'bisect')

PROJECT = re.compile(r'[a-z][a-z0-9]*(-[a-z0-9]+)*')
STEP_NAME = re.compile(r'[a-z][a-z0-9-]{0,40}')
ENV_NAME = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
ENV_VALUE = re.compile(r'[A-Za-z0-9:/_.@%+=,-]{0,512}')
TOOL_NAME = re.compile(r'[a-z0-9][a-z0-9._:/@-]{0,63}')
TOOL_VERSION = re.compile(r'[0-9][0-9A-Za-z._+-]{0,31}')
TASK_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9:_./-]{0,63}')
ARG = re.compile(r'[ -~]{1,300}')
REL_PATH = re.compile(r'[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*')
URL = re.compile(r'http://(localhost|127\.0\.0\.1):[0-9]{2,5}(/[A-Za-z0-9._/-]*)?')
ENVRC_LINE = re.compile(r'[ -~]{1,200}')
# Names a repo must not set: they would change how the sandbox itself starts.
FORBIDDEN_ENV = re.compile(r'(PATH|HOME|USER|LOGNAME|SHELL|IFS|PS4|BASH_ENV|ENV|CDPATH|TMPDIR|LANG|LC_.*|'
                           r'LD_.*|DYLD_.*|PYTHON.*|MISE_.*|XDG_.*|GIT_.*|PG.*|DESKTOP_CI|DESKTOP_CI_.*|TURBO_.*|NODE_OPTIONS|CI)')
RESERVED_STEPS = {'source-import', 'toolchain-install', 'toolchain-verify', 'network-proof', 'fixture-database',
                  'fixture-environment', 'application-checks', 'task-run', 'source-identity',
                  'tracked-source-unchanged'}
# Steps every job starts and ends with; step_names puts the project's own steps between them.
PRELUDE_STEPS = ('source-import', 'toolchain-install', 'toolchain-verify')
EPILOGUE_STEPS = ('source-identity', 'tracked-source-unchanged')
MIN_PORT, MAX_PORT = 1024, 65535
# Ports of services a job must never reach or shadow inside its namespace.
RESERVED_PORTS = {5433}
CENSUS = ('none', 'preflight-history')
# The guest account for a project is `ci-<project>`; Linux caps user names at 32.
MAX_PROJECT = 28
REQUIRED_VERSION = 1
REPORT_NAME = re.compile(r'[A-Za-z0-9@+._#:-]{1,200}\.json')
# A git pathspec in a trusted profile's force_full_paths: relative, plain characters, no `..`, `.` or empty component,
# and so no magic (`:(...)`), no negation (`!`), no option (`-`), no absolute path.
PATHSPEC = re.compile(r'[A-Za-z0-9@+_*][A-Za-z0-9@+._*-]*(/[A-Za-z0-9@+_*][A-Za-z0-9@+._*-]*)*/?|\.[A-Za-z0-9@+_*-][A-Za-z0-9@+._*-]*(/[A-Za-z0-9@+_*][A-Za-z0-9@+._*-]*)*/?')
MAX_FORCE_PATHS = 32
MAX_PATHSPEC = 200
MAX_CARRIED = 64  # protocol.MAX_REPORTS: a result carries at most as many reports as it can list
MAX_UNREACHABLE = 16
MAX_UNFORCED_AGE_HOURS = 720  # 30 days; the ledger-side bound on how old the newest forced green may be (ledger.Ledger.decide)
MAX_UNFORCED_GREENS = 20  # ledger.MAX_HISTORY: the history cannot show a forced green further back, so a larger limit is never reached
MAX_FORCED_ENV = 8
# The job unit's ceilings on the guest (8 vCPU, 19 GiB). The unit gets the defaults unless a config asks for another
# value inside the bounds: the CPU cap cannot go above the guest's cores, nor the memory cap leave the guest less than 3 GiB.
UNIT_DEFAULTS = {'cpu_percent': 800, 'memory_gb': 14}
UNIT_BOUNDS = {'cpu_percent': (100, 800), 'memory_gb': (4, 16)}
SERVICE_KINDS = ('tcp', 'postgres')
# Account names. A project's execution account is `ci-<project>` and its cache account is `cc-<project>`. The
# prefixes differ, so no cache account name can equal any execution account name, whatever the project names are
# (a `-cache` suffix would not do: projects `p` and `p-cache` would both claim `ci-p-cache`). Both fit Linux's
# 32-character user names for every valid project name.
EXECUTION_PREFIX, CACHE_PREFIX = 'ci-', 'cc-'
MAX_CACHE_PROJECT = MAX_PROJECT


def execution_account_name(project: str) -> str:
    return EXECUTION_PREFIX + project


def cache_account_name(project: str) -> str:
    return CACHE_PREFIX + project
# The loopback port the read-only cache server is bridged to inside the no-network phase (cache projects only).
CACHE_PORT = 47871


class ConfigError(Exception):
    """The project config is missing, malformed or outside the tool's limits."""


def _fail(message: str):
    raise ConfigError(message)


def _table(value: Any, where: str, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if type(value) is not dict:
        _fail(f'{where} must be a table')
    extra = set(value) - allowed
    if extra:
        _fail(f'{where} has unknown keys: {", ".join(sorted(extra))}')
    missing = required - set(value)
    if missing:
        _fail(f'{where} needs: {", ".join(sorted(missing))}')
    return value


def _string(value: Any, pattern: re.Pattern, where: str) -> str:
    if type(value) is not str or not pattern.fullmatch(value):
        _fail(f'{where} is invalid')
    return value


def _int(value: Any, low: int, high: int, where: str) -> int:
    if type(value) is not int or not low <= value <= high:
        _fail(f'{where} must be an integer from {low} to {high}')
    return value


def _bool(value: Any, where: str) -> bool:
    if type(value) is not bool:
        _fail(f'{where} must be true or false')
    return value


def _list(value: Any, where: str, limit: int) -> list:
    if type(value) is not list or len(value) > limit:
        _fail(f'{where} must be a list of at most {limit}')
    return value


def _port(value: Any, where: str) -> int:
    port = _int(value, MIN_PORT, MAX_PORT, where)
    if port in RESERVED_PORTS:
        _fail(f'{where}: port {port} is reserved')
    return port


def _env_name(value: Any, where: str) -> str:
    name = _string(value, ENV_NAME, where)
    if FORBIDDEN_ENV.fullmatch(name):
        _fail(f'{where}: {name} cannot be set by a project')
    return name


def _command(table: dict, where: str, with_warm: bool = False) -> dict:
    """task = "name" (+ args) or run = ["argv", ...]; exactly one."""
    if ('task' in table) == ('run' in table):
        _fail(f'{where} needs exactly one of task or run')
    command: dict[str, Any] = {'task': None, 'argv': None, 'args': []}
    if 'task' in table:
        command['task'] = _string(table['task'], TASK_NAME, f'{where}.task')
        command['args'] = [_string(a, ARG, f'{where}.args') for a in _list(table.get('args', []), f'{where}.args', 16)]
    else:
        if 'args' in table:
            _fail(f'{where}.args only goes with task')
        argv = _list(table['run'], f'{where}.run', 32)
        if not argv:
            _fail(f'{where}.run is empty')
        command['argv'] = [_string(a, ARG, f'{where}.run') for a in argv]
    if with_warm:
        warm = table.get('warm_run')
        command['warm_argv'] = (None if warm is None else
                                [_string(a, ARG, f'{where}.warm_run') for a in _list(warm, f'{where}.warm_run', 32)])
        if warm is not None and not warm:
            _fail(f'{where}.warm_run is empty')
        if warm is not None and 'run' not in table:
            _fail(f'{where}.warm_run only goes with run')
    return command


def _step(value: Any, where: str, names: set[str], network_allowed: bool, max_timeout: int) -> dict:
    table = _table(value, where, {'name', 'task', 'args', 'run', 'network', 'timeout'}, {'name'})
    name = _string(table['name'], STEP_NAME, f'{where}.name')
    if name in RESERVED_STEPS or name in names:
        _fail(f'{where}: step name {name} is reserved or repeated')
    names.add(name)
    network = _bool(table.get('network', False), f'{where}.network')
    if network and not network_allowed:
        _fail(f'{where}: only [[setup]] steps may use the network')
    step = _command(table, where)
    step.update(name=name, network=network, timeout=_int(table.get('timeout', 180), 10, max_timeout, f'{where}.timeout'))
    return step


def _service(value: Any, where: str, taken_ports: set[int], taken_env: set[str], taken_exports: set[str]) -> dict:
    kind = value.get('kind') if type(value) is dict else None
    if kind == 'tcp':
        table = _table(value, where, {'kind', 'ports', 'health_http'}, {'kind', 'ports'})
        ports = [_port(p, f'{where}.ports') for p in _list(table['ports'], f'{where}.ports', 8)]
        if not ports or len(set(ports)) != len(ports):
            _fail(f'{where}.ports must be a nonempty list of distinct ports')
        health = table.get('health_http')
        service: dict[str, Any] = {'kind': 'tcp', 'ports': ports,
                                   'health_http': None if health is None else _string(health, URL, f'{where}.health_http')}
    elif kind == 'postgres':
        table = _table(value, where, {'kind', 'mode', 'port', 'major', 'url_env', 'settings', 'admin_url_env',
                                      'job_database'}, {'kind', 'mode', 'port'})
        mode = table['mode']
        if mode not in ('persistent', 'container'):
            _fail(f'{where}.mode must be persistent or container')
        port = _port(table['port'], f'{where}.port')
        service = {'kind': 'postgres', 'mode': mode, 'ports': [port]}
        if mode == 'container':
            if {'admin_url_env', 'job_database'} & set(table):
                _fail(f'{where}: admin_url_env and job_database are for persistent clusters')
            service['major'] = _int(table.get('major'), 10, 99, f'{where}.major')
            service['url_env'] = _env_name(table.get('url_env'), f'{where}.url_env')
            settings = _list(table.get('settings', []), f'{where}.settings', 16)
            service['settings'] = [_string(s, re.compile(r'[a-z_.]+=[A-Za-z0-9_.-]+'), f'{where}.settings') for s in settings]
            _claim_env(taken_env, service['url_env'], where)
        else:
            if {'major', 'url_env', 'settings'} & set(table):
                _fail(f'{where}: major, url_env and settings are for container clusters')
            service['job_database'] = None
            if 'job_database' in table:
                job = _table(table['job_database'], f'{where}.job_database',
                             {'admin_url_env', 'runner_role', 'runner_password_env', 'export'},
                             {'admin_url_env', 'runner_role', 'runner_password_env', 'export'})
                if type(job['export']) is not dict:
                    _fail(f'{where}.job_database.export must be a table')
                export = job['export']
                if not export:
                    _fail(f'{where}.job_database.export is empty')
                for name, who in export.items():
                    _env_name(name, f'{where}.job_database.export')
                    if who not in ('admin', 'runner'):
                        _fail(f'{where}.job_database.export values are admin or runner')
                    _claim_env(taken_exports, name, where)
                service['job_database'] = {
                    'admin_url_env': _env_name(job['admin_url_env'], f'{where}.job_database.admin_url_env'),
                    'runner_role': _string(job['runner_role'], re.compile(r'[a-z_][a-z0-9_]{0,62}'),
                                           f'{where}.job_database.runner_role'),
                    'runner_password_env': _env_name(job['runner_password_env'],
                                                    f'{where}.job_database.runner_password_env'),
                    'export': dict(sorted(export.items()))}
    else:
        _fail(f'{where}.kind must be one of: {", ".join(SERVICE_KINDS)}')
    for port in service['ports']:
        if port in taken_ports:
            _fail(f'{where}: port {port} is used twice')
        taken_ports.add(port)
    return service


def _claim_env(taken: set[str], name: str, where: str) -> None:
    if name in taken:
        _fail(f'{where}: environment name {name} is set twice')
    taken.add(name)


def validate(raw: Any) -> dict:
    """Validate a parsed config; return a normalized, JSON-serializable dict."""
    top = _table(raw, 'config', {'version', 'project', 'source', 'toolchain', 'env', 'fixture', 'service',
                                 'setup', 'prepare', 'checks', 'bisect', 'limits', 'cache'},
                 {'version', 'project', 'checks'})
    if top['version'] != VERSION or type(top['version']) is not int:
        _fail(f'config version must be {VERSION}')
    project = _string(top['project'], PROJECT, 'project')
    if len(project) > MAX_PROJECT:
        _fail('project is too long')

    source = _table(top.get('source', {}), 'source', {'lockfile', 'envrc_allow'})
    lockfile = _string(source.get('lockfile', 'pnpm-lock.yaml'), REL_PATH, 'source.lockfile')
    envrc = [_string(line, ENVRC_LINE, 'source.envrc_allow') for line in _list(source.get('envrc_allow', []),
                                                                                'source.envrc_allow', 16)]

    toolchain = _table(top.get('toolchain', {}), 'toolchain', {'pins'})
    pins = toolchain.get('pins', {})
    if type(pins) is not dict:
        _fail('toolchain.pins must be a table')
    for tool, version in pins.items():
        _string(tool, TOOL_NAME, 'toolchain.pins')
        _string(version, TOOL_VERSION, f'toolchain.pins.{tool}')
    if len(pins) > 16:
        _fail('toolchain.pins has too many tools')

    taken_env: set[str] = set()
    env = top.get('env', {})
    if type(env) is not dict:
        _fail('env must be a table')
    if len(env) > 64:
        _fail('env has too many entries')
    for name, value in env.items():
        _env_name(name, 'env')
        _string(value, ENV_VALUE, f'env.{name}')
        _claim_env(taken_env, name, 'env')

    fixture = _table(top.get('fixture', {}), 'fixture', {'env_file', 'guest_env'})
    env_file = fixture.get('env_file')
    if env_file is not None:
        env_file = _string(env_file, REL_PATH, 'fixture.env_file')
        if env_file.startswith('.git/') or env_file == '.git':
            _fail('fixture.env_file cannot be inside .git')
    guest_env = [_env_name(n, 'fixture.guest_env') for n in _list(fixture.get('guest_env', []), 'fixture.guest_env', 32)]
    for name in guest_env:
        _claim_env(taken_env, name, 'fixture.guest_env')

    limits = _table(top.get('limits', {}), 'limits', {'job_seconds', *UNIT_BOUNDS})
    max_job = _int(limits.get('job_seconds', 1500), 300, 3600, 'limits.job_seconds')
    unit = {name: _int(limits[name], *UNIT_BOUNDS[name], f'limits.{name}') for name in UNIT_BOUNDS if name in limits}
    max_step = max_job - 240

    taken_ports: set[int] = set()
    taken_exports: set[str] = set()
    services = [_service(s, f'service[{i}]', taken_ports, taken_env, taken_exports)
                for i, s in enumerate(_list(top.get('service', []), 'service', 8))]
    if taken_exports & set(env):
        _fail('a job_database export would override a static [env] name')
    if sum(1 for s in services if s['kind'] == 'postgres' and s['mode'] == 'persistent' and s['job_database']) > 1:
        _fail('at most one persistent postgres service may have a job_database')

    names: set[str] = set()
    setup = [_step(s, f'setup[{i}]', names, True, max_step) for i, s in enumerate(_list(top.get('setup', []), 'setup', 16))]
    offline = None
    for i, step in enumerate(setup):
        if step['network'] and offline is not None:
            _fail(f'setup[{i}]: a network step cannot follow {offline!r}, a step without network that may see the '
                  'fixtures; they could leave copies (a file, a process) that a networked step could carry out. '
                  'Put every network step first')
        if not step['network'] and offline is None:
            offline = setup[i]['name']
    prepare = [_step(s, f'prepare[{i}]', names, False, max_step)
               for i, s in enumerate(_list(top.get('prepare', []), 'prepare', 16))]

    checks = _table(top['checks'], 'checks', {'census', 'timeout', 'phase'}, {'phase'})
    census = checks.get('census', 'none')
    if census not in CENSUS:
        _fail(f'checks.census must be one of: {", ".join(CENSUS)}')
    phases = []
    phase_names: set[str] = set()
    for i, phase in enumerate(_list(checks['phase'], 'checks.phase', 8)):
        where = f'checks.phase[{i}]'
        table = _table(phase, where, {'name', 'task', 'args', 'run', 'warm_run'}, {'name'})
        name = _string(table['name'], STEP_NAME, f'{where}.name')
        if name in phase_names:
            _fail(f'{where}: phase name {name} repeated')
        phase_names.add(name)
        command = _command(table, where, with_warm=True)
        command['name'] = name
        phases.append(command)
    if not phases:
        _fail('checks.phase needs at least one phase')
    if census == 'preflight-history' and [p['name'] for p in phases] != ['lint', 'typecheck', 'test']:
        _fail("census 'preflight-history' needs phases named lint, typecheck, test in that order")
    timeout = _int(checks.get('timeout', max_step - 180), 60, max_step, 'checks.timeout')

    bisect = None
    if 'bisect' in top:
        table = _table(top['bisect'], 'bisect', {'run'}, {'run'})
        argv = [_string(a, ARG, 'bisect.run') for a in _list(table['run'], 'bisect.run', 32)]
        if not argv or not any('{task}' in a for a in argv):
            _fail('bisect.run must contain {task}')
        if any(re.search(r'\{(?!task\}|package\})', a) for a in argv):
            _fail('bisect.run only knows {task} and {package}')
        bisect = {'argv': argv}

    config = {'version': VERSION, 'project': project,
            'source': {'lockfile': lockfile, 'envrc_allow': envrc},
            'toolchain': {'pins': dict(sorted(pins.items()))},
            'env': dict(sorted(env.items())),
            'fixture': {'env_file': env_file, 'guest_env': guest_env},
            'services': services, 'setup': setup, 'prepare': prepare,
            'checks': {'census': census, 'timeout': timeout, 'phases': phases},
            'bisect': bisect, 'limits': {'job_seconds': max_job, **unit}}  # the unit's own keys only when set: the hash of a plain config stays
    if 'cache' in top:  # absent means absent: a config without [cache] normalizes (and hashes) exactly as before
        cache = _table(top['cache'], 'cache', {'turbo', 'forced_env', 'nightly_env'}, {'turbo'})
        if len(project) > MAX_CACHE_PROJECT:
            _fail(f'a project with a cache is at most {MAX_CACHE_PROJECT} characters (the cache account is cc-<project>)')
        if CACHE_PORT in taken_ports:
            _fail(f'port {CACHE_PORT} is reserved for the cache of a project that has one')
        config['cache'] = {'turbo': _string(cache['turbo'], TOOL_VERSION, 'cache.turbo')}
        for key in ('forced_env', 'nightly_env'):  # optional, and omitted from the normal form when absent (the hash of a plain cache config stays)
            if key in cache:
                extra = cache[key]
                if type(extra) is not dict or len(extra) > MAX_FORCED_ENV:
                    _fail(f'cache.{key} must be a table of at most {MAX_FORCED_ENV} entries')
                for name, value in extra.items():
                    _env_name(name, f'cache.{key}')
                    _string(value, ENV_VALUE, f'cache.{key}.{name}')
                    _claim_env(taken_env, name, f'cache.{key}')
                if taken_exports & set(extra):
                    _fail(f'cache.{key} would override a job_database export')
                config['cache'][key] = dict(sorted(extra.items()))
    return config


def validate_unreachable(value: Any) -> list:
    """The private addresses a job must prove it cannot reach: a non-empty list of [IP address, port].

    Names are refused: the proof runs without DNS, so a name would count as blocked whatever the network allows.
    An error names an entry by its position and never shows it, because the addresses are private."""
    if type(value) is not list or not 1 <= len(value) <= MAX_UNREACHABLE:
        _fail(f'unreachable must be a list of 1 to {MAX_UNREACHABLE} [IP address, port] pairs')
    seen = set()
    for number, entry in enumerate(value, 1):
        if not (type(entry) is list and len(entry) == 2 and type(entry[0]) is str and type(entry[1]) is int
                and 1 <= entry[1] <= 65535):
            _fail(f'unreachable entry {number} is not an [IP address, port] pair')
        if '%' in entry[0]:  # an unknown zone fails in the resolver, which the proof would take for a blocked target
            _fail(f'unreachable entry {number} has a zone suffix (%), which is not supported')
        try:
            seen.add((ipaddress.ip_address(entry[0]), entry[1]))
        except ValueError:
            raise ConfigError(f'unreachable entry {number} is not an IP address') from None
    if len(seen) != len(value):
        _fail('unreachable names an address and port twice')
    return value


def validate_required(raw: Any) -> dict:
    """Validate the caller's trusted required profile; return it normalized.

    A profile states what a green full check (operations `checks` and `warm`)
    must prove, whatever the gated commit's own `.desktop-ci.toml` says: the
    phases that ran, a positive and failure-free census, and the test reports
    that must exist. The commit's config may narrow how checks run, never what
    they must show.
    """
    table = _table(raw, 'required profile',
                   {'version', 'phases', 'census', 'min_tests_passed', 'critical_suite_pattern', 'required_reports',
                    'force_full_paths', 'max_carried', 'max_unforced_age_hours', 'max_unforced_greens'},
                   {'version', 'phases', 'census', 'min_tests_passed', 'required_reports'})
    if type(table['version']) is not int or table['version'] != REQUIRED_VERSION:
        _fail(f'required profile version must be {REQUIRED_VERSION}')
    phases = [_string(p, STEP_NAME, 'required.phases') for p in _list(table['phases'], 'required.phases', 8)]
    if not phases or len(set(phases)) != len(phases):
        _fail('required.phases must be a nonempty list of distinct names')
    if table['census'] not in CENSUS or table['census'] == 'none':
        _fail('required.census must name a census')
    minimum = _int(table['min_tests_passed'], 1, 10_000_000, 'required.min_tests_passed')
    pattern = table.get('critical_suite_pattern')
    if pattern is not None:
        _string(pattern, re.compile(r'[ -~]{1,200}'), 'required.critical_suite_pattern')
        try:
            re.compile(pattern)
        except re.error:
            _fail('required.critical_suite_pattern is not a regex')
    reports = table['required_reports']
    if type(reports) is not dict or len(reports) > 64:
        _fail('required.required_reports must be a table of at most 64 reports')
    for name, floor in reports.items():
        _string(name, REPORT_NAME, 'required.required_reports')
        _int(floor, 0, 10_000_000, f'required.required_reports.{name}')
    profile = {'version': REQUIRED_VERSION, 'phases': phases, 'census': table['census'],
               'min_tests_passed': minimum, 'critical_suite_pattern': pattern,
               'required_reports': dict(sorted(reports.items()))}
    # The receipt v4 fields (and the two unforced bounds that followed them) are optional and OMITTED when absent, so a
    # profile written before them normalizes to the same dict it always did.
    if 'force_full_paths' in table:
        paths = _list(table['force_full_paths'], 'required.force_full_paths', MAX_FORCE_PATHS)
        for path in paths:
            if type(path) is not str or len(path) > MAX_PATHSPEC or not PATHSPEC.fullmatch(path):
                _fail('required.force_full_paths has an entry that is not a plain relative pathspec')
        if len(set(paths)) != len(paths):
            _fail('required.force_full_paths repeats an entry')
        profile['force_full_paths'] = list(paths)
    if 'max_carried' in table:
        profile['max_carried'] = _int(table['max_carried'], 0, MAX_CARRIED, 'required.max_carried')
    if 'max_unforced_age_hours' in table:
        profile['max_unforced_age_hours'] = _int(table['max_unforced_age_hours'], 1, MAX_UNFORCED_AGE_HOURS,
                                                 'required.max_unforced_age_hours')
    if 'max_unforced_greens' in table:
        profile['max_unforced_greens'] = _int(table['max_unforced_greens'], 1, MAX_UNFORCED_GREENS,
                                              'required.max_unforced_greens')
    return profile


def parse_toml(text: str) -> dict:
    """Parse TOML text into the raw tables the worker re-validates (no normalizing)."""
    if tomllib is None:  # pragma: no cover
        _fail('TOML parsing needs Python 3.11 or newer')
    if len(text.encode()) > MAX_CONFIG_BYTES:
        _fail(f'{CONFIG_FILE} is larger than {MAX_CONFIG_BYTES} bytes')
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        _fail(f'{CONFIG_FILE} is not valid TOML: {exc}')


def parse(text: str) -> dict:
    """Parse and validate TOML text."""
    return validate(parse_toml(text))


def unit_limits(config: dict) -> dict:
    """What the config asks of the job unit beyond its defaults (empty when it asks nothing)."""
    return {name: config['limits'][name] for name in UNIT_BOUNDS if name in config['limits']}


def config_sha256(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def cache_identity(project: str, pins: dict, turbo: str) -> str:
    """What a host-side ledger of cache state is valid for: one project, its toolchain pins and its Turbo version.

    The same three inputs the guest's cache profile uses, without the guest's OS facts (the controller does not
    know them; a guest change is a new store, which the first job after it re-fills). Another identity is no ledger."""
    descriptor = {'name': 'desktop-ci-ledger-v1', 'project': project, 'pins': dict(sorted(pins.items())), 'turbo': turbo}
    return hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode()).hexdigest()


def has_persistent_job_database(config: dict) -> dict | None:
    for service in config['services']:
        if service['kind'] == 'postgres' and service['mode'] == 'persistent' and service['job_database']:
            return service
    return None


def step_names(config: dict, operation: str) -> list[str]:
    """The ordered step names a job of OPERATION reports; controller and worker agree."""
    if operation not in OPERATIONS:
        raise ConfigError('unknown operation')
    names = list(PRELUDE_STEPS)
    names += [s['name'] for s in config['setup']]
    names.append('network-proof')
    if has_persistent_job_database(config):
        names.append('fixture-database')
    names += [s['name'] for s in config['prepare']]
    if config['fixture']['env_file']:
        names.append('fixture-environment')
    if operation == 'bisect' and not config['bisect']:
        raise ConfigError('this project defines no [bisect] command')
    return names + [check_step(operation), *EPILOGUE_STEPS]


def check_step(operation: str) -> str:
    """The step that runs the project's own checks (or the bisect task)."""
    return 'task-run' if operation == 'bisect' else 'application-checks'


def step_order_problem(names: list[str], operation: str, complete: bool) -> tuple[str, str] | None:
    """Why NAMES cannot be (a prefix of) a step list `step_names` produces, or None.

    The list is project-specific in the middle (setup, prepare, fixture steps) and fixed at both ends:
    the prelude, then `network-proof`, the check step, and the epilogue. Returns ('missing', why) when a
    COMPLETE list lacks a mandatory step, else ('malformed', why): a repeated name, a step out of its
    place, or a step of another operation. A red job stops at its first failure, so its list is judged
    with complete=False: a prefix, which may stop anywhere but may not skip a mandatory step before the
    last one it reached (the steps between are the project's, so only the config can say which of its
    own steps a prefix needs)."""
    check = check_step(operation)
    mandatory = [*PRELUDE_STEPS, 'network-proof', check, *EPILOGUE_STEPS]
    if complete:
        for name in mandatory:
            if name not in names:
                return 'missing', f'the receipt lacks the {name} step'
    if len(set(names)) != len(names):
        return 'malformed', 'a step name repeats'
    for index, name in enumerate(names[:len(PRELUDE_STEPS)]):
        if name != PRELUDE_STEPS[index]:
            return 'malformed', f'step {index + 1} is not {PRELUDE_STEPS[index]}'
    ranks = {name: rank for rank, name in enumerate(
        [*PRELUDE_STEPS, 'network-proof', 'fixture-database', 'fixture-environment', check, *EPILOGUE_STEPS])}
    last, checked = -1, False
    for name in names:
        if name in RESERVED_STEPS and name not in ranks:
            return 'malformed', f'a {name} step is not part of a {operation} job'
        if name in ranks:
            if ranks[name] <= last:
                return 'malformed', f'step {name} is out of order'
            last = ranks[name]
            checked = checked or name == check
        elif checked:
            return 'malformed', f'step {name} comes after {check}'
    reached = max((i for i, name in enumerate(mandatory) if name in names), default=-1)
    for name in mandatory[:reached + 1]:
        if name not in names:
            return 'malformed', f'the steps skip {name}'
    return None
