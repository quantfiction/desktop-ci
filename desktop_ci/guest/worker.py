"""Desktop CI guest worker: one bounded check job for an exact commit.

Runs as root inside a transient systemd unit on the CI VM. Root only
supervises: per-job services, SQL, firewall rules, and every step runs as the
project's own account (`ci-<project>`, one UID per project) with supplementary
groups and capabilities cleared and no-new-privileges set. A project's
directories are writable by that account, so root never writes, chowns or
creates anything beneath them: those changes go through userfs.py run as the
project user, and test evidence is read by census.py run as the project user.
Steps with network access (toolchain install, `network = true` setup) run with
no fixture file on disk, no leftover processes, and an nftables block that
rejects the account's loopback and private-range connections. After setup,
nothing has network access except fixed loopback bridges to the project's
declared test services (see network.py).

The project's `.desktop-ci.toml` (normalized by the controller, validated
again here by ci_config) says which mise tasks run, which services exist and
what fixture env the job sees. The guest admin's policy file
(/etc/desktop-ci/<project>.json) bounds which persistent ports and Postgres
majors a project may ask for; a repo cannot widen it.

Prints `CI_DESKTOP_STAGE:` progress lines and, for a completed job (green
or red), exactly one `CI_DESKTOP_RESULT:` line that the controller validates
with protocol.validate_result. Anything else is an error: it prints
`CI_DESKTOP_ERROR:` and exits nonzero, and the controller fails the attempt
visibly. It never writes gate records, candidates, or artifacts outside the
guest.
"""
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import census  # noqa: E402  (shipped beside this file)
import ipcclean  # noqa: E402
import ci_config  # noqa: E402
import userfs  # noqa: E402

PROFILE = {
    'name': 'desktop-ci-v3', 'ubuntu': '24.04', 'architecture': 'x86_64',
    'heapMiB': 6144, 'thirdPartyInstallScripts': False,
    'applicationNetwork': 'loopback-bridges-to-declared-guest-test-services-only',
    'publicNetwork': 'toolchain-install-and-network-setup-steps-only',
    'cache': 'none-wiped-before-every-job',
    'fixture': 'per-job-database-or-per-job-container',
}
FILES = ('worker.py', 'network.py', 'network_proof.py', 'receiver.py', 'ci_config.py', 'census.py', 'userfs.py', 'ipcclean.py',
         'cache_server.py', 'cache_promote.py')
FULL_CHECKS = ('checks', 'warm')
CARRY_RESTORE_BYTES = 100 * 10**6  # what one restore may print (cache_promote.MAX_RESTORE plus its envelopes)
FIXED_BLOCKED_TARGETS = 4  # what network_proof.py tests besides the request's list: two public, two loopback
RESULT_LIMIT = 65536  # protocol.MAX_RESULT_BYTES (the guest does not ship protocol.py; a test keeps them equal)
RUNS_ROOT = '/tmp/preflight-runs'  # the project's private /tmp, bound by the job's unit
TASK_ID = re.compile(r'(//|@?[a-z0-9._-]+(/[a-z0-9._-]+)?)#[a-z0-9:_-]+')
JOB_ROOT = Path('/var/lib/mindhive-ci-validation')
GATE_HOME = Path('/var/lib/desktop-ci')  # root-owned; each projects/<name> belongs to ci-<name>
# The cache store lives at GATE_HOME/cache/<project>/{turbo,evidence}: root-owned parents, each project's own
# directories belong to cc-<project> (guest/provision.sh), never to the project account.
CACHE_MAX_BYTES = 10 * 10**9  # per project
CACHE_MAX_AGE_DAYS = 14
CACHE_TEAM = 'desktop-ci'  # fixed and non-secret: the cache server serves one project's store to anyone who asks
CACHE_PROMOTE_SECONDS = 300
CACHE_PROMOTE_MIN_SECONDS = 20  # less job time than this left: no promote
POLICY_DIR = Path('/etc/desktop-ci')
FIXTURE_ROOT = Path('/etc/desktop-ci/fixtures')  # root-only; never readable by a project account
MISE = '/usr/local/bin/mise'
DOCKER = '/usr/bin/docker'
LOCK_FILE = '/run/lock/mindhive-ci-validation.lock'
PROJECT: str
ACCOUNT_NAME: str
PROJECT_HOME: Path
PROFILE_HOME: Path
HOME: Path
WORK: Path
REPO: Path
JOB_CACHE: Path
CACHE = None  # None: the cache is off. Set only when the policy allows it AND the config asks for it (see configure_workspace)
CACHE_ACCOUNT_NAME: str
CACHE_HOME: Path
CACHE_PROFILE: str
NETWORK_BLOCK = None  # the UID whose loopback/private connections nftables currently rejects
CLEAN = {'HOME': '/nonexistent', 'USER': 'ci', 'LOGNAME': 'ci',
         'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
         'CI': 'true', 'DESKTOP_CI': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'DO_NOT_TRACK': '1',
         'TURBO_TELEMETRY_DISABLED': '1', 'TURBO_DAEMON': 'false',
         'TURBO_CACHE': 'local:rw', 'MISE_YES': '1',
         'NODE_OPTIONS': '--max-old-space-size=6144'}
PRINTABLE = re.compile(r'[^ -~]')
FIXTURE_VALUE = re.compile(r'[A-Za-z0-9:/_.@%+=,-]*')
PYTHON = '/usr/bin/python3'
FIXTURE_SUFFIX = '.' + 'env'
FIXTURE_FILE = 'ci-fixture' + FIXTURE_SUFFIX
NFT = '/usr/sbin/nft'
LOOPBACK_PROBE = ("import socket,sys;s=socket.socket();s.settimeout(3)\n"
                  "try:\n s.connect(('127.0.0.1',int(sys.argv[1])))\nexcept OSError:\n raise SystemExit(0)\nraise SystemExit(7)")


def profile_sha256(code_hashes, project='', pins=None):
    descriptor = {'descriptor': PROFILE, 'code_sha256': code_hashes, 'project': project,
                  'pins': dict(sorted((pins or {}).items()))}
    return hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode()).hexdigest()


def cache_profile_sha256(project, pins, turbo):
    """The identity of what a cached Turbo entry may be reused for: the project, the OS and architecture, the
    toolchain pins and the Turbo version the config declares. The worker's own code is NOT part of it (a worker
    change must not throw the cache away), and neither is the job: the checkout path below is fixed by it.
    The first 16 hex digits name the store directory and the checkout."""
    descriptor = {'name': 'desktop-ci-cache-v1', 'ubuntu': PROFILE['ubuntu'], 'architecture': PROFILE['architecture'],
                  'project': project, 'pins': dict(sorted(pins.items())), 'turbo': turbo}
    return hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode()).hexdigest()[:16]


def configure_workspace(project, profile, cache=None):
    """Name this job's paths: one project, one execution profile.

    CACHE is the config's `[cache]` table plus the pins, or None (the default and every job of a project that has
    not turned the cache on). Without it nothing below differs from a guest that has never heard of a cache. With
    it the checkout lives at a fixed path set by the cache profile, not by the worker's code, because Turbo task
    hashes and cached output carry the checkout path."""
    global PROJECT, ACCOUNT_NAME, PROJECT_HOME, PROFILE_HOME, HOME, WORK, REPO, JOB_CACHE
    global CACHE, CACHE_ACCOUNT_NAME, CACHE_HOME, CACHE_PROFILE
    if not isinstance(profile, str) or not re.fullmatch('[0-9a-f]{64}', profile):
        raise ValueError('Invalid execution profile')
    if not isinstance(project, str) or not ci_config.PROJECT.fullmatch(project) or len(project) > ci_config.MAX_PROJECT:
        raise ValueError('Invalid project')
    if cache is not None and len(project) > ci_config.MAX_CACHE_PROJECT:
        raise ValueError('Invalid project for a cache')
    PROJECT = project
    ACCOUNT_NAME = 'ci-' + project
    PROJECT_HOME = GATE_HOME / 'projects' / project
    HOME = PROJECT_HOME / 'home'
    CACHE = cache
    if cache is None:
        PROFILE_HOME = PROJECT_HOME / 'profiles' / profile
    else:
        CACHE_ACCOUNT_NAME = ci_config.cache_account_name(project)
        CACHE_HOME = GATE_HOME / 'cache' / project
        CACHE_PROFILE = cache_profile_sha256(project, cache['pins'], cache['turbo'])
        PROFILE_HOME = PROJECT_HOME / 'profiles' / ('cache-' + CACHE_PROFILE)
    WORK = PROFILE_HOME / 'work'
    REPO = WORK / 'repo'
    JOB_CACHE = PROFILE_HOME / 'turbo-job'
    CLEAN['TURBO_CACHE_DIR'] = str(JOB_CACHE)
    CLEAN['HOME'] = str(HOME)
    CLEAN['USER'] = CLEAN['LOGNAME'] = ACCOUNT_NAME
    CLEAN['MISE_TRUSTED_CONFIG_PATHS'] = str(REPO)


def private_json(path, data):
    with open(path, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as out:
        json.dump(data, out, sort_keys=True, indent=2)
        out.write('\n')


def load(root):
    assert os.getuid() == 0
    assert root.parent == JOB_ROOT and re.fullmatch('[0-9a-f]{32}', root.name)
    assert not root.is_symlink() and root.stat().st_uid == 0
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    release = Path('/etc/os-release').read_text()
    assert 'ID=ubuntu\n' in release and 'VERSION_ID="24.04"' in release
    assert os.uname().machine == PROFILE['architecture']
    request = json.loads((root / 'request.json').read_text())
    assert request['job_id'] == root.name and re.fullmatch('[0-9a-f]{64}', request['nonce'])
    assert Path('/etc/hostname').read_text().strip() == request['hostname']
    runner = Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower()
    assert request['runner_id'] == runner
    check_unreachable(request)
    config = ci_config.validate(request['config'])  # the raw tables; same code, same normalized result
    assert request['operation'] in ci_config.OPERATIONS
    check_request_binding(request, config)
    if request['operation'] == 'bisect':
        assert type(request['task']) is str and TASK_ID.fullmatch(request['task']) and config['bisect']
    else:
        assert request['task'] is None
    hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in FILES}
    assert hashes == request['code_sha256']
    assert request['profile_sha256'] == profile_sha256(hashes, config['project'], config['toolchain']['pins'])
    configure_for(config, request['profile_sha256'])
    return request, config


def check_unreachable(request):
    """The guest refuses a job that does not say what must be unreachable, whatever the controller did."""
    try:
        ci_config.validate_unreachable(request.get('unreachable'))
    except ci_config.ConfigError as error:
        raise AssertionError(str(error)) from None  # its messages never show an address


def configure_for(config, profile):
    """Name the job's paths. The cache is on only if the config has a `[cache]` table AND the guest policy allows it:
    a repo cannot turn it on for itself, and a policy that allows it does nothing for a config that has no table."""
    cache = None
    if 'cache' in config:
        assert load_policy(config['project'])['cache'], 'the cache is not allowed by the guest policy for this project'
        cache = {**config['cache'], 'pins': config['toolchain']['pins']}
    configure_workspace(config['project'], profile, cache)


def check_request_binding(request, config):
    """The caller binds the project and the required profile; the commit's config cannot change either.

    A config that names another project would get that project's account,
    policy, fixtures and cache. A required profile is validated again here and
    must agree with the phases the config runs."""
    assert type(request['project']) is str and request['project'] == config['project'], 'project mismatch'
    required, sha = request['required'], request['required_sha256']
    assert (required is None) == (sha is None)
    if required is not None:
        assert re.fullmatch('[0-9a-f]{64}', sha) and ci_config.validate_required(required) == required
        if request['operation'] in FULL_CHECKS:
            assert [p['name'] for p in config['checks']['phases']] == required['phases'], \
                'phases differ from the required profile'
    if 'force' in request:  # only the controller sends it, only for a job it decided to force, only to a cache project
        assert request['force'] is True and 'cache' in config, 'force is for a cache job and is exactly true'
    if 'nightly' in request:  # only the nightly's forced job
        assert request['nightly'] is True and request.get('force') is True and 'cache' in config, \
            'nightly is for a forced cache job and is exactly true'
    assert request.get('unit', {}) == ci_config.unit_limits(config), 'the unit limits are the config\'s'  # the root receiver set them from this


def load_policy(project):
    """The guest admin's bounds for this project; absent means no services and no cache."""
    path = POLICY_DIR / (project + '.json')
    if not path.exists():
        return {'persistent_ports': [], 'postgres_majors': [], 'cache': False}
    info = path.stat()
    assert info.st_uid == 0 and not stat.S_IMODE(info.st_mode) & 0o022 and not path.is_symlink()
    policy = json.loads(path.read_text())
    assert set(policy) <= {'persistent_ports', 'postgres_majors', 'cache'}
    assert all(type(p) is int for p in policy.get('persistent_ports', []))
    assert all(type(p) is int for p in policy.get('postgres_majors', []))
    assert type(policy.get('cache', False)) is bool
    return {'persistent_ports': policy.get('persistent_ports', []), 'postgres_majors': policy.get('postgres_majors', []),
            'cache': policy.get('cache', False)}


def check_services_against_policy(config, policy):
    for service in config['services']:
        if service['kind'] == 'tcp' or service['mode'] == 'persistent':
            assert set(service['ports']) <= set(policy['persistent_ports']), 'service port outside guest policy'
        else:
            assert service['major'] in policy['postgres_majors'], 'postgres major outside guest policy'


def guest_fixture(project):
    """Guest-generated fixture values for PROJECT: root-owned, 0600, KEY=VALUE lines."""
    path = FIXTURE_ROOT / (project + FIXTURE_SUFFIX)
    if not path.exists():
        return {}
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == 0
    data = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith('#'):
            key, value = line.split('=', 1)
            assert ci_config.ENV_NAME.fullmatch(key) and key not in data and FIXTURE_VALUE.fullmatch(value)
            data[key] = value
    return data


def db_url(admin_url, name, user, password, port):
    admin = urlsplit(admin_url)
    assert admin.scheme == 'postgresql' and admin.hostname == 'localhost' and admin.port == port
    return urlunsplit(('postgresql', quote(user, safe='') + ':' + quote(password, safe='')
                       + f'@localhost:{port}', '/' + name, '', ''))


def account():
    """The project's own unprivileged account: no supplementary groups, never root."""
    info = pwd.getpwnam(ACCOUNT_NAME)
    assert info.pw_uid != 0 and info.pw_gid != 0, 'project account is privileged'
    assert os.getgrouplist(ACCOUNT_NAME, info.pw_gid) == [info.pw_gid], 'project account has supplementary groups'
    return info


def drop_privileges(network):
    """The argv prefix that runs a command as the project account (in an empty network namespace unless NETWORK)."""
    info = account()
    return ([] if network else ['/usr/bin/unshare', '--net']) + [
        '/usr/bin/setpriv', '--reuid', str(info.pw_uid), '--regid', str(info.pw_gid),
        '--clear-groups', '--no-new-privs', '--bounding-set=-all']


def as_user(command, env, cwd, timeout, network=False, stdin=None, capture=False):
    """Run COMMAND as the project account; quiet helper for non-step housekeeping."""
    return subprocess.run(drop_privileges(network) + command, env=env, cwd=cwd, input=stdin,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=timeout, check=False)


def rel(path):
    return str(Path(path).relative_to(PROJECT_HOME))


def user_fs(*args, stdin=None):
    """A change beneath PROJECT_HOME, made by the project account through userfs.py (never as root)."""
    done = as_user([PYTHON, '-B', '-c', Path(userfs.__file__).read_text(), args[0], str(PROJECT_HOME), *args[1:]],
                   CLEAN, str(PROJECT_HOME), 600, stdin=stdin)
    assert done.returncode == 0, f'workspace change {args[0]} was refused'


def remove_ipc():
    """Remove every SysV IPC object the account owns; the job refuses to go on if one is left. (The job unit
    already has a private IPC namespace, so this is the second layer.)"""
    try:
        ipcclean.remove_owned(account().pw_uid)
    except ipcclean.IpcError as error:
        raise AssertionError('the account still owns IPC objects: ' + str(error)) from error


def reap_user_processes():
    """Kill whatever the project account left running (a networked step must not outlive its window)."""
    as_user(['/usr/bin/kill', '-KILL', '-1'], CLEAN, str(PROJECT_HOME), 30, network=True)


def firewall_ruleset(uid):
    """Reject the account's loopback and private-range connections; DNS to the local stub stays open.

    Public egress is what a networked step needs. Loopback is where the guest's
    persistent test services listen, and the private ranges are the VM's host
    and LAN."""
    private4 = '10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16'
    private6 = '::1, fc00::/7, fe80::/10'
    return (f'table inet desktop_ci\ndelete table inet desktop_ci\ntable inet desktop_ci {{\n'
            f'  chain output {{\n    type filter hook output priority 0; policy accept;\n'
            f'    meta skuid {uid} ip daddr 127.0.0.53 udp dport 53 accept\n'
            f'    meta skuid {uid} ip daddr 127.0.0.53 tcp dport 53 accept\n'
            f'    meta skuid {uid} oifname "lo" reject\n'
            f'    meta skuid {uid} ip daddr {{ {private4} }} reject\n'
            f'    meta skuid {uid} ip6 daddr {{ {private6} }} reject\n  }}\n}}\n')


def install_loopback_block(uid):
    """Install the block for UID and prove it with a real connection; fail closed on any doubt."""
    global NETWORK_BLOCK
    NETWORK_BLOCK = None
    done = subprocess.run([NFT, '-f', '-'], input=firewall_ruleset(uid), text=True, capture_output=True,
                          timeout=30, check=False)
    assert done.returncode == 0, 'could not install the setup network block'
    listing = subprocess.run([NFT, 'list', 'table', 'inet', 'desktop_ci'], capture_output=True, text=True,
                             timeout=30, check=False)
    assert listing.returncode == 0 and f'meta skuid {uid} oifname "lo" reject' in listing.stdout, \
        'the setup network block is not in place'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(4)
        code = as_user([PYTHON, '-B', '-c', LOOPBACK_PROBE, str(listener.getsockname()[1])], CLEAN,
                       str(PROJECT_HOME), 20, network=True).returncode
    assert code == 0, 'the setup network block does not stop loopback connections'
    NETWORK_BLOCK = uid


# ---- the Turbo cache: off unless the guest policy and the project's config both turn it on --------------------

# Every cache program runs `python -I -B -c <code>` in a directory the project cannot write, with no PYTHON* variable.
# -I is isolated mode: no PYTHON* environment, no user site, and no current directory or script directory on sys.path,
# so a `json.py` or `sitecustomize.py` a job planted anywhere it can write is never imported.
ISOLATED = ['-I', '-B']
CACHE_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}


def cache_code(name):
    """The text of a shipped cache module (it runs as another account, so it is passed as code, never as a path)."""
    return (Path(__file__).resolve().parent / name).read_text()


def cache_log(root, name, text):
    """A line for the root-only job log; the cache never writes a line anywhere a job could read."""
    try:
        with open(root / name, 'ab', opener=lambda p, f: os.open(p, f, 0o600)) as out:
            out.write(printable(text, 400).encode() + b'\n')
    except OSError:
        pass


NOLOGIN_SHELLS = ('/usr/sbin/nologin', '/sbin/nologin', '/usr/bin/nologin', '/bin/false', '/usr/bin/false')


def cache_account():
    """The cache account `cc-<project>`: its own unprivileged user with no shell and no supplementary groups, and
    not the execution account of ANY project (its uid and gid are none of theirs), so no project's job can be it."""
    assert CACHE_ACCOUNT_NAME == ci_config.cache_account_name(PROJECT) and CACHE_ACCOUNT_NAME.startswith(ci_config.CACHE_PREFIX)
    info = pwd.getpwnam(CACHE_ACCOUNT_NAME)
    mine = account()
    assert info.pw_uid not in (0, mine.pw_uid) and info.pw_gid not in (0, mine.pw_gid), \
        'the cache account is not its own unprivileged account'
    for other in pwd.getpwall():
        assert not other.pw_name.startswith(ci_config.EXECUTION_PREFIX) or (
            other.pw_uid != info.pw_uid and other.pw_gid != info.pw_gid), 'the cache account is a project execution account'
    assert info.pw_shell in NOLOGIN_SHELLS, 'the cache account has a login shell'
    assert os.getgrouplist(CACHE_ACCOUNT_NAME, info.pw_gid) == [info.pw_gid], 'the cache account has supplementary groups'
    return info


def verify_cache_roots():
    """Read-only checks, as root, that the store belongs to the cache account alone (the project account cannot write it)."""
    info = cache_account()
    parent = os.lstat(CACHE_HOME.parent)
    assert stat.S_ISDIR(parent.st_mode) and parent.st_uid == 0 and not parent.st_mode & 0o022, \
        'the guest cache layout is not root-owned'
    for path in (CACHE_HOME, CACHE_HOME / 'turbo', CACHE_HOME / 'evidence'):
        status = os.lstat(path)
        assert stat.S_ISDIR(status.st_mode) and status.st_uid == info.pw_uid and stat.S_IMODE(status.st_mode) == 0o700, \
            'the cache store is not provisioned for its account'
    return info


def drop_cache():
    """The argv prefix that runs a command as the cache account in an empty network namespace: it has no network at all."""
    info = cache_account()
    return ['/usr/bin/unshare', '--net', '/usr/bin/setpriv', '--reuid', str(info.pw_uid), '--regid', str(info.pw_gid),
            '--clear-groups', '--no-new-privs', '--bounding-set=-all']


def as_cache(command, timeout, stdin=None):
    return subprocess.run(drop_cache() + command, env=CACHE_ENV, cwd='/', input=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False)


def evict_cache(root):
    """Keep the store within its age and size bounds before this job reads it. Best effort: it never fails a job."""
    spec = {'store': str(CACHE_HOME), 'keep_profile': CACHE_PROFILE, 'max_bytes': CACHE_MAX_BYTES,
            'max_age_days': CACHE_MAX_AGE_DAYS}
    try:
        done = as_cache([PYTHON, *ISOLATED, '-c', cache_code('cache_promote.py'), 'evict', json.dumps(spec)], 120)
        cache_log(root, 'cache-evict.log', f'exit {done.returncode} {done.stdout[:300].decode("utf-8", "replace")}'
                  f'{done.stderr[:200].decode("utf-8", "replace")}')
    except Exception as error:  # noqa: BLE001
        cache_log(root, 'cache-evict.log', 'evict failed: ' + type(error).__name__)


def cache_env(port):
    """What the no-network inside phase adds when a cache server is bridged: read from it, write only the job's own dir."""
    return {'TURBO_CACHE': 'local:rw,remote:r', 'TURBO_API': f'http://127.0.0.1:{port}',
            'TURBO_TEAM': CACHE_TEAM, 'TURBO_TOKEN': CACHE_TEAM}


def cache_ready(path):
    """Whether the server answers its status request over its socket within a few seconds."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(5)
                probe.connect(str(path))
                probe.sendall(b'GET /v8/artifacts/status HTTP/1.1\r\nHost: cache\r\nConnection: close\r\n\r\n')
                if probe.recv(64).startswith(b'HTTP/1.1 200'):
                    return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def start_cache_server(root):
    """The job's read-only cache server as the cache account, or None (then the job runs without a remote).

    It listens on a unix socket in the job's root-only directory, handed to it already bound: there is no guest port
    for anything to connect to, and it runs with no network of its own. A server that does not answer never fails
    a job: the cache is an optimisation."""
    path = root / 'cache.sock'
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    child = None
    try:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(32)
        spec = json.dumps({'fd': listener.fileno(), 'store': str(CACHE_HOME), 'profile': CACHE_PROFILE})
        with open(root / 'cache-server.log', 'xb', opener=lambda p, f: os.open(p, f, 0o600)) as log:
            child = subprocess.Popen(drop_cache() + [PYTHON, *ISOLATED, '-c', cache_code('cache_server.py'), spec],
                                     pass_fds=(listener.fileno(),), stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, env=CACHE_ENV, cwd='/', start_new_session=True)
    except OSError as error:
        cache_log(root, 'cache-server.note', 'could not start: ' + type(error).__name__)
        return None
    finally:
        listener.close()
    if cache_ready(path):
        return child
    cache_log(root, 'cache-server.note', 'did not answer; the job runs without the remote cache')
    stop_cache_server(child)
    return None


def stop_cache_server(child):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
            child.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            break
    child.poll()


def promote_green_job(root, manifest, began, job_seconds, replace=False):
    """After a GREEN full job: install what it executed and passed into the project's cache store. True when both
    programs finished cleanly, False when nothing was promoted or anything went wrong (the verdict never depends on it).

    REPLACE is for a forced job, which ran everything: its entries and evidence replace the store's.

    The verdict is already printed and written, and nothing here can change it: every failure, timeout and
    surprise ends in a line in a root-only log. A trusted reader (as the project account, which owns the job's
    files) lists what may be promoted; a validated writer (as the cache account, which owns the store and cannot
    reach the job) installs it. Neither sees the other's files."""
    left = int(job_seconds - 10 - (time.monotonic() - began))
    budget = min(CACHE_PROMOTE_SECONDS, left)
    if budget < CACHE_PROMOTE_MIN_SECONDS:
        cache_log(root, 'cache-promote.log', 'skipped: no time left in the job')
        return False
    origin = {'job_id': root.name, 'commit': manifest['commit'], 'tree': manifest['tree'],
              'finished_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    reader_spec = {'repo': str(REPO), 'job_cache': str(JOB_CACHE), 'runs_root': RUNS_ROOT, 'green': True}
    writer_spec = {'store': str(CACHE_HOME), 'profile': CACHE_PROFILE, 'origin': origin, 'max_bytes': CACHE_MAX_BYTES}
    if replace:
        writer_spec['replace'] = True
    reader = writer = None
    try:
        with open(root / 'cache-promote-reader.log', 'ab', opener=lambda p, f: os.open(p, f, 0o600)) as reader_log, \
                open(root / 'cache-promote-writer.log', 'ab', opener=lambda p, f: os.open(p, f, 0o600)) as writer_log:
            reader = subprocess.Popen(
                drop_privileges(False) + [PYTHON, *ISOLATED, '-c', cache_code('cache_promote.py'), 'reader',
                                          json.dumps(reader_spec)],
                env=CACHE_ENV, cwd='/', stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=reader_log,
                start_new_session=True)
            writer = subprocess.Popen(
                drop_cache() + [PYTHON, *ISOLATED, '-c', cache_code('cache_promote.py'), 'writer', json.dumps(writer_spec)],
                env=CACHE_ENV, cwd='/', stdin=reader.stdout, stdout=writer_log, stderr=writer_log,
                start_new_session=True)
            reader.stdout.close()
            codes = []
            deadline = time.monotonic() + budget
            for child in (writer, reader):
                codes.append(child.wait(timeout=max(1, deadline - time.monotonic())))
        cache_log(root, 'cache-promote.log', f'reader exit {codes[1]}, writer exit {codes[0]}')
        return codes == [0, 0]
    except Exception as error:  # noqa: BLE001  (a promote failure must never touch the verdict)
        cache_log(root, 'cache-promote.log', 'promote failed: ' + type(error).__name__)
        for child in (reader, writer):
            if child is not None and child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        return False


class Job:
    def __init__(self, root, state, names, deadline):
        self.root = root
        self.state = state
        self.names = names
        self.deadline = deadline

    def remaining(self, limit):
        left = self.deadline - (time.monotonic() - self.state['started'])
        return min(limit, max(1, int(left)))

    def step(self, name, command, env, cwd, timeout=180, public=False, inside=False):
        """Run one named step as ci; returns (exit_code, log_path)."""
        assert name == self.names[len(self.state['steps'])]
        # A step on the guest's own network never runs without the block in place.
        assert not public or NETWORK_BLOCK == account().pw_uid, 'public network step without the loopback block'
        argv = drop_privileges(public or inside) + command
        log = self.root / (name + '.log')
        print('CI_DESKTOP_STAGE: ' + name, flush=True)
        began = time.monotonic()
        with open(log, 'xb', opener=lambda p, f: os.open(p, f, 0o600)) as out:
            child = subprocess.Popen(argv, env=env, cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                     start_new_session=True, umask=0o022)
            try:
                code = child.wait(timeout=self.remaining(timeout))
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
                code = 124
        self.state['steps'].append({'name': name, 'exit_code': code,
                                    'duration_ms': int((time.monotonic() - began) * 1000)})
        private_json(self.root / 'state.json', self.state)
        return code, log

    def require(self, name, command, env, cwd, **options):
        """A step whose failure ends the job red (fail-fast)."""
        code, log = self.step(name, command, env, cwd, **options)
        if code:
            raise Red(code)
        return log


class Red(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def network_module(root):
    spec = importlib.util.spec_from_file_location('trusted_net', root / 'network.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def printable(text, limit=300):
    text = PRINTABLE.sub(' ', str(text)).strip()
    return text[:limit] or '?'


def mise_argv(spec, args=None, warm=False):
    """The argv for one task/run spec, always through mise so the pinned toolchain applies."""
    if spec['task']:
        extra = spec['args'] if args is None else args
        return [MISE, 'run', spec['task']] + (['--'] + extra if extra else [])
    argv = spec['argv']
    if warm and spec.get('warm_argv'):
        argv = spec['warm_argv']
    return [MISE, 'exec', '--'] + argv


def check_command(config, operation):
    """The shell line for the application-checks step: one command per phase."""
    calls = [shlex.join(mise_argv(phase, warm=operation == 'warm')) for phase in config['checks']['phases']]
    if operation == 'warm':
        return 'status=0; ' + '; '.join(call + ' || status=1' for call in calls) + '; exit "$status"'
    return ' && '.join(calls)  # stops at the first red phase, with its exit code


def empty_metrics():
    return {'lint_s': None, 'typecheck_s': None, 'test_s': None, 'tests_passed': None,
            'tests_failed': None, 'tests_pending': None, 'critical_skipped': None,
            'reports': None, 'report_counts': None, 'cache_hits': None, 'cache_misses': None,
            'failed_tests': []}


def census_name(config, request):
    """The caller's required profile decides the census; the commit's config cannot turn it off."""
    return request['required']['census'] if request['required'] else config['checks']['census']


def census_profile(request):
    """What the census must prove: the caller's required profile, else only what the evidence itself shows."""
    return request['required'] or {'required_reports': {}, 'critical_suite_pattern': None}


def check_hits(hits):
    """The cache hits the census names: at most MAX_CARRIED distinct test tasks, each with its 16-hex Turbo hash."""
    assert type(hits) is list and len(hits) <= census.MAX_CARRIED, 'the carried hits are malformed'
    tasks = set()
    for hit in hits:
        assert (type(hit) is dict and set(hit) == {'task', 'hash'} and type(hit['task']) is str
                and type(hit['hash']) is str and TASK_ID.fullmatch(hit['task'])
                and census.TEST_TASK.fullmatch(hit['task']) and census.HASH.fullmatch(hit['hash'])
                and hit['task'] not in tasks), 'the carried hits are malformed'
        tasks.add(hit['task'])
    return hits


def run_census(request, state, green, carry=False):
    """The job's test evidence, read by census.py as the project account and checked again here.

    With CARRY (a cache job that was served by the remote cache and is green) the census also names the test tasks the
    cache served that have no report of the job's own, and this returns (metrics, failed_tasks, hits); otherwise it
    returns (metrics, failed_tasks) exactly as it always did.

    Raises AssertionError, with a message safe to show, on anything missing or
    invalid; the caller lets that end a green job and ignores it for a red one."""
    asked = {'repo': str(REPO), 'commit': state['commit'], 'operation': request['operation'],
             'green': green, 'profile': census_profile(request), 'runs_root': RUNS_ROOT}
    if carry:
        asked['carry'] = True
    argument = json.dumps(asked)
    done = as_user([PYTHON, '-B', '-c', Path(census.__file__).read_text(), argument], CLEAN, str(PROJECT_HOME),
                   300, network=True, capture=True)
    try:
        answer = json.loads(done.stdout[:4_000_000])
    except ValueError:
        answer = None
    assert type(answer) is dict, 'the test census was unreadable'
    assert done.returncode == 0 and 'error' not in answer, printable(answer.get('error', 'census failed'), 200)
    assert set(answer) == {'metrics', 'failed_tasks'} | ({'carry'} if carry else set()) and type(answer['metrics']) is dict
    base = set(empty_metrics())
    assert base <= set(answer['metrics']) <= base | {'task_times'}, 'the test census has the wrong fields'
    times = answer['metrics'].get('task_times', [])
    assert type(times) is list and len(times) <= census.MAX_TASK_TIMES, 'the test census has a bad task time list'
    assert type(answer['failed_tasks']) is list and len(answer['failed_tasks']) <= 128
    if not carry:
        return answer['metrics'], answer['failed_tasks']
    assert type(answer['carry']) is dict and set(answer['carry']) == {'hits'}, 'the test census has a bad carry answer'
    return answer['metrics'], answer['failed_tasks'], check_hits(answer['carry']['hits'])


def restore_carried(hits):
    """As the cache account, the stored evidence of the cache hits (see cache_promote.restore); fails closed.

    The answer is data from a store the job cannot reach, but it is still only data: merge_carried checks it."""
    spec = {'store': str(CACHE_HOME), 'profile': CACHE_PROFILE, 'wanted': [[hit['task'], hit['hash']] for hit in hits]}
    try:
        done = as_cache([PYTHON, *ISOLATED, '-c', cache_code('cache_promote.py'), 'restore', json.dumps(spec)], 240)
    except subprocess.TimeoutExpired:
        raise AssertionError('restoring the carried test reports timed out') from None
    try:
        answer = json.loads(done.stdout[:CARRY_RESTORE_BYTES])
    except ValueError:
        answer = None
    assert done.returncode == 0 and type(answer) is dict, 'restoring the carried test reports failed'
    assert (set(answer) == {'entries', 'missing'} and type(answer['entries']) is list
            and type(answer['missing']) is list), 'the cache restore answer is malformed'
    return answer


ORIGIN_FIELDS = {'job_id': re.compile('[0-9a-f]{32}'), 'commit': re.compile('[0-9a-f]{40}'),
                 'tree': re.compile('[0-9a-f]{40}'), 'finished_at': re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')}


def merge_carried(request, metrics, hits, restored, repo):
    """The job's metrics with the reports of its cache hits added, and the `carried` record, or AssertionError.

    The test tasks Turbo served from the cache wrote no report this run; the store keeps the green report of the run
    that built each one. Every restored report is judged here by the census's own strict reader, as if the job had
    written it, and then counts toward every floor with the reports the job did write. Nothing is trusted because it
    was stored: the entry must be the task and hash asked for, and its origin names the job and commit that ran it.
    The result is a new metrics dict; the input is not changed."""
    check_hits(hits)
    assert (type(restored) is dict and set(restored) == {'entries', 'missing'} and type(restored['entries']) is list
            and type(restored['missing']) is list), 'the cache restore answer is malformed'
    for gone in restored['missing']:
        assert type(gone) is dict, 'the cache restore answer is malformed'
        raise AssertionError(f'a carried test report is unavailable: {printable(gone.get("task"), 120)} '
                             f'({printable(gone.get("reason"), 120)})')
    asked = {(hit['task'], hit['hash']) for hit in hits}
    got = []
    for item in restored['entries']:
        assert (type(item) is dict and set(item) == {'task', 'hash', 'origin', 'report'} and type(item['task']) is str
                and type(item['hash']) is str), 'the cache restore answer is malformed'
        got.append((item['task'], item['hash']))
    assert len(got) == len(set(got)) and set(got) == asked, 'the cache restore answer does not match the request'
    profile = census_profile(request)
    critical = re.compile(profile['critical_suite_pattern']) if profile.get('critical_suite_pattern') else None
    counts = dict(metrics['report_counts'] or {})
    summaries, carried = {}, {}
    for item in sorted(restored['entries'], key=lambda entry: entry['task']):
        origin = item['origin']
        assert (type(origin) is dict and set(origin) == set(ORIGIN_FIELDS)
                and all(type(origin[key]) is str and pattern.fullmatch(origin[key]) for key, pattern in ORIGIN_FIELDS.items())), \
            'the cache restore answer has an invalid origin'
        name = census.report_name(item['task'])
        assert name not in counts, 'a test report is both run and carried: ' + printable(name, 120)
        try:
            summaries[name] = census.report_summary(json.dumps(item['report']), critical, repo)
        except (census.CensusError, TypeError, ValueError, RecursionError) as error:
            raise AssertionError(f'a carried test report is not valid: {printable(name, 120)} ({printable(error, 120)})') from None
        carried[name] = {'hash': item['hash'], 'origin_job': origin['job_id'], 'origin_commit': origin['commit']}
    try:
        census.judge_reports(summaries, profile, True, carry=True)  # every carried report is green and fully run
    except census.CensusError as error:
        raise AssertionError(f'a carried test report is not valid: {printable(error, 200)}') from None
    counts.update({name: summary['passed'] for name, summary in summaries.items()})
    assert len(counts) <= census.MAX_REPORTS, f'more than {census.MAX_REPORTS} test reports'
    assert counts, 'no test reports'
    for name, floor in (profile['required_reports'] or {}).items():
        assert name in counts, 'a required test report is missing: ' + printable(name, 120)
        assert counts[name] >= floor, 'a required test report ran too few tests: ' + printable(name, 120)
    merged = dict(metrics)
    merged['report_counts'] = dict(sorted(counts.items()))
    merged['reports'] = len(counts)
    for key, field in (('tests_passed', 'passed'), ('tests_failed', 'failed'), ('tests_pending', 'pending'),
                       ('critical_skipped', 'critical_skipped')):
        merged[key] = metrics[key] + sum(summary[field] for summary in summaries.values())
    return merged, dict(sorted(carried.items()))


def verify_project_roots():
    """Read-only checks, as root, that the project's directory is the project account's alone."""
    info = account()
    for path in (GATE_HOME, GATE_HOME / 'projects'):
        status = os.lstat(path)
        assert stat.S_ISDIR(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o022, \
            'the guest layout is not root-owned'
    status = os.lstat(PROJECT_HOME)
    assert stat.S_ISDIR(status.st_mode) and status.st_uid == info.pw_uid and stat.S_IMODE(status.st_mode) == 0o700, \
        'the project directory is not provisioned for its account'


SHARED_SCRATCH = ('/var/tmp', '/dev/shm', '/dev/mqueue', '/run/lock')  # world-writable places an account could leave a copy in


def sweep_shared_scratch():
    """Delete what any project account left in the guest's shared scratch directories.

    Root only runs `find -delete` here: it unlinks a symlink instead of following it, and nothing of the
    accounts is running (reaped), so there is nothing to race. Every project account is swept, not just
    this one's, because a copy another project left would be readable by this job."""
    uids = sorted({entry.pw_uid for entry in pwd.getpwall() if entry.pw_name.startswith('ci-')})
    places = [p for p in SHARED_SCRATCH if os.path.isdir(p) and not os.path.islink(p)]
    if not uids or not places:
        return
    owners = ['(', *sum((['-uid', str(uid), '-o'] for uid in uids), [])[:-1], ')']
    done = subprocess.run(['/usr/bin/find', *places, '-xdev', '-mindepth', '1', *owners, '-delete'],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=False)
    assert done.returncode in (0, 1), 'could not sweep the shared scratch directories'  # 1: a non-empty foreign dir


def wipe(*paths, contents_only=False, keep=()):
    """Remove trees below the project directory, as the project account (rm never follows a symlink)."""
    if contents_only:
        command = ['/usr/bin/find', *map(str, paths), '-mindepth', '1', '-maxdepth', '1',
                   *sum((['!', '-name', name] for name in keep), []),
                   '-exec', '/usr/bin/rm', '-rf', '--one-file-system', '--', '{}', '+']
    else:
        command = ['/usr/bin/rm', '-rf', '--one-file-system', '--', *map(str, paths)]
    if as_user(command, CLEAN, str(PROJECT_HOME), 900).returncode:
        # A job can make its own directories unreadable; it is allowed to clear them again.
        as_user(['/usr/bin/chmod', '-R', 'u+rwX', '--', *map(str, paths)], CLEAN, str(PROJECT_HOME), 900)
        assert as_user(command, CLEAN, str(PROJECT_HOME), 900).returncode == 0, 'could not clear the project workspace'


def reset_workspace():
    """A job starts from nothing: no HOME, tmp, checkout, cache or scratch file from any earlier job.

    A step that sees fixtures can write them anywhere its account can write, and the next job's first steps
    have the public network, so nothing the account owns may survive between jobs. The price is a cold
    toolchain and package install every job, and no cache.

    Root only inspects and reaps. Every directory below the project's own is created and removed by the
    project account, so a symlink a job left behind cannot make a privileged write land somewhere else."""
    verify_project_roots()
    reap_user_processes()  # a crashed earlier job may have left some behind
    sweep_shared_scratch()
    user_fs('heal', 'home', 'tmp', 'profiles')  # unlink links a job left behind, so the removals below see none
    # Everything in the project directory goes except `tmp`, which the unit has bound over /tmp (emptied next).
    wipe(PROJECT_HOME, contents_only=True, keep=('tmp',))
    user_fs('mkdirs', 'tmp')
    wipe(PROJECT_HOME / 'tmp', contents_only=True)
    user_fs('mkdirs', 'home', 'tmp', rel(PROFILE_HOME), rel(WORK), rel(JOB_CACHE))


def write_pins(pins):
    """The project's own global mise config: its pins, nobody else's."""
    lines = ['[tools]'] + [f'{json.dumps(tool)} = {json.dumps(version)}' for tool, version in sorted(pins.items())]
    user_fs('heal', rel(HOME / '.config' / 'mise' / 'config.toml'))
    user_fs('write', rel(HOME / '.config' / 'mise' / 'config.toml'), '600', stdin='\n'.join(lines).encode() + b'\n')


def stage_fixture(present, config, base):
    """Put the fixture file (and its repo link) in place for steps that may see it, or take it away.

    Steps with network access never see it: it is removed first, and whatever
    such a step left running is killed, so nothing can wait for it to appear."""
    link = config['fixture']['env_file']
    if link:
        user_fs('remove', rel(REPO / link))
    user_fs('remove', rel(WORK / FIXTURE_FILE))
    if present:
        data = ''.join(f'{k}={v}\n' for k, v in base.items()).encode()
        user_fs('write', rel(WORK / FIXTURE_FILE), '600', 'excl', stdin=data)
        if link:
            user_fs('symlink', rel(REPO / link), str(WORK / FIXTURE_FILE))


def verify_pins(log, pins):
    """The `mise ls --current --json` log must show each pin as a current version."""
    text = log.read_text()
    start = text.find('{')  # mise prints warnings (stderr) before the JSON
    assert start >= 0, 'no mise listing'
    listing, _ = json.JSONDecoder().raw_decode(text[start:])
    for tool, version in pins.items():
        assert any(entry.get('version') == version and entry.get('active', True) for entry in listing.get(tool, [])), \
            f'{tool} {version} is not the active version'


def run_setup_steps(job, config, base):
    """The project's setup steps: every network step first, with no fixture anywhere; then the fixture goes
    in once and the remaining steps run without network.

    Order is enforced (config validation refuses anything else, and this asserts it again): a step that sees
    fixtures can leave copies in HOME, the checkout or a process, and no cleanup is airtight, so no network
    step may run once one has. Each network step's leftover processes are killed before anything else runs."""
    if any(step['network'] for step in config['setup']):
        stage_fixture(False, config, base)
    staged = False
    for step in config['setup']:
        if step['network']:
            assert not staged, 'network step after a step that may see the fixtures'
            job.require(step['name'], mise_argv(step), CLEAN, REPO, timeout=step['timeout'], public=True)
            reap_user_processes()
        else:
            if not staged:
                stage_fixture(True, config, base)
                staged = True
            job.require(step['name'], mise_argv(step), CLEAN | base, REPO, timeout=step['timeout'])
    if not staged:
        stage_fixture(True, config, base)


class Services:
    """The job's test services: bridges for persistent ones, a container per job for the rest."""

    def __init__(self, config, root, policy):
        self.config = config
        self.root = root
        self.containers = []
        self.exports = {}  # env set by services other than a per-job database
        self.bridges = []  # (port, target)
        check_services_against_policy(config, policy)

    def start(self, job_id):
        for service in self.config['services']:
            if service['kind'] == 'tcp' or service['mode'] == 'persistent':
                self.bridges += [(port, f'127.0.0.1:{port}') for port in service['ports']]
                continue
            port = service['ports'][0]
            name = 'desktop-ci-' + job_id[:12] + f'-{port}'
            sockdir = self.root / f'pg-{port}'
            sockdir.mkdir(mode=0o700)
            image = f'postgres:{service["major"]}'
            subprocess.run([DOCKER, 'image', 'inspect', image], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)  # a job never pulls
            user, password = 'ci_test', secrets.token_hex(16)
            settings = [arg for s in service['settings'] for arg in ('-c', s)]
            subprocess.run([DOCKER, 'run', '-d', '--rm', '--name', name, '--label', 'desktop-ci.job=' + job_id,
                            '--network', 'none', '--cap-drop', 'ALL', '--cap-add', 'CHOWN', '--cap-add', 'DAC_OVERRIDE',
                            '--cap-add', 'FOWNER', '--cap-add', 'SETUID', '--cap-add', 'SETGID',
                            '--security-opt', 'no-new-privileges', '--memory', '6g', '--pids-limit', '1024',
                            '-v', f'{sockdir}:/var/run/postgresql',
                            '-e', 'POSTGRES_USER=' + user, '-e', 'POSTGRES_PASSWORD=' + password,
                            '-e', 'POSTGRES_DB=postgres', image,
                            '-c', 'listen_addresses=', '-c', 'unix_socket_directories=/var/run/postgresql'] + settings,
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            self.containers.append(name)
            self.wait_ready(name, user)
            self.bridges.append((port, str(sockdir / '.s.PGSQL.5432')))
            self.exports[service['url_env']] = f'postgres://{user}:{password}@127.0.0.1:{port}/postgres?sslmode=disable'

    @staticmethod
    def wait_ready(name, user):
        deadline = time.monotonic() + 90
        initialized = False
        while time.monotonic() < deadline:
            logs = subprocess.run([DOCKER, 'logs', name], capture_output=True, text=True, timeout=20, check=False)
            initialized = initialized or 'PostgreSQL init process complete' in logs.stdout + logs.stderr
            if initialized and subprocess.run([DOCKER, 'exec', name, 'pg_isready', '-h', '/var/run/postgresql',
                                               '-U', user], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                              timeout=20, check=False).returncode == 0:
                return
            time.sleep(0.5)
        raise RuntimeError('postgres container did not become ready')

    def stop(self):
        for name in self.containers:
            subprocess.run([DOCKER, 'rm', '-fv', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=60, check=False)

    def proof_spec(self, guest, job_db):
        runner = None
        if job_db:
            runner = {'port': job_db['port'], 'role': job_db['runner_role'],
                      'password': guest[job_db['runner_password_env']]}
        http = [s['health_http'] for s in self.config['services'] if s['kind'] == 'tcp' and s['health_http']]
        return {'tcp': sorted(port for port, _ in self.bridges), 'http': http, 'pg_runner': runner}


def reap_stale_containers():
    """Jobs are serialized, so any labelled container is left over from a dead job."""
    listing = subprocess.run([DOCKER, 'ps', '-aq', '--filter', 'label=desktop-ci.job'], capture_output=True,
                             text=True, timeout=30, check=False).stdout.split()
    for container in listing:
        subprocess.run([DOCKER, 'rm', '-fv', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60, check=False)


def job_database_info(config, guest):
    service = ci_config.has_persistent_job_database(config)
    if not service:
        return None
    job = service['job_database']
    return {'port': service['ports'][0], **job}


def fixture_env(config, guest):
    """Static project env plus the guest values the project asked for."""
    env = dict(config['env'])
    for name in config['fixture']['guest_env']:
        assert name in guest, f'guest fixture lacks {name}'
        env[name] = guest[name]
    return env


def write_env_file(path, env):
    writer = ("import os,sys;fd=os.open(sys.argv[1],os.O_WRONLY|os.O_TRUNC|os.O_NOFOLLOW);"
              "os.fchmod(fd,0o600);os.write(fd,os.environ['DESKTOP_FIXTURE_DATA'].encode());os.close(fd)")
    return ['/usr/bin/python3', '-B', '-c', writer, str(path)], {'DESKTOP_FIXTURE_DATA': ''.join(f'{k}={v}\n' for k, v in env.items())}


def inside(root):
    """Second half, in a fresh network namespace that has only loopback."""
    request, config = load(root)
    state = json.loads((root / 'state.json').read_text())
    names = ci_config.step_names(config, request['operation'])
    job = Job(root, state, names, config['limits']['job_seconds'] - 60)
    guest = guest_fixture(config['project'])
    env = CLEAN | fixture_env(config, guest)
    net = network_module(root)
    job_db = job_database_info(config, guest)
    runtime = json.loads((root / 'runtime.json').read_text())
    exports = runtime['exports']
    ports = runtime['ports']
    forced = request.get('force') is True
    nightly = request.get('nightly') is True
    if CACHE:  # how the Turbo cache served this job, for the schema 4 result
        state['cache'] = 'forced' if forced else 'used' if 'cache' in runtime else 'unavailable'
    proxies = net.start_inside(root, request['runner_id'], request['hostname'], ports)
    env = env | exports
    if 'cache' in runtime:  # only ever set by a cache job's outside phase, for the one fixed bridged port
        assert CACHE and runtime['cache'] == {'port': ci_config.CACHE_PORT}, 'a cache bridge without a cache profile'
        env = env | cache_env(ci_config.CACHE_PORT)
    pg = None
    if job_db:
        pg = env | {'PGHOST': 'localhost', 'PGPORT': str(job_db['port']), 'PGUSER': job_db['runner_role'],
                    'PGDATABASE': 'postgres', 'PGPASSWORD': guest[job_db['runner_password_env']]}
    name = None
    try:
        spec = {'tcp': ports, 'http': runtime['http'], 'pg_runner': (
            {'port': job_db['port'], 'role': job_db['runner_role'], 'password': guest[job_db['runner_password_env']]}
            if job_db else None), 'unreachable': request['unreachable']}
        # Isolated: its cwd is the job's checkout, which must not supply a module to the proof.
        proof = job.require('network-proof', ['/usr/bin/python3', *ISOLATED, '-c', (root / 'network_proof.py').read_text()],
                            env | {'DESKTOP_CI_PROOF': json.dumps(spec)}, REPO, timeout=60, inside=True)
        assert json.loads(proof.read_text()) == {
            'tcpReachable': sorted(ports), 'httpOk': len(runtime['http']), 'pgRunnerNonSuperuser': bool(job_db),
            'blockedTargets': FIXED_BLOCKED_TARGETS + len(request['unreachable']), 'dockerSocketDenied': True,
            'noCapabilities': True, 'noSupplementalGroups': True, 'noNewPrivileges': True}
        if job_db:
            starttime = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
            prefix = config['project'].replace('-', '_')
            name = f'{prefix}_test_{os.getpid()}_{starttime}_{root.name[:6]}'
            state['fixture_database'] = name
            # A fresh database per job, migrated by the project's own prepare steps.
            job.require('fixture-database', ['/usr/bin/psql', '-X', '-v', 'ON_ERROR_STOP=1', '-c',
                                             f'CREATE DATABASE {name} OWNER {job_db["runner_role"]}'],
                        pg, REPO, inside=True)
            admin_url = guest[job_db['admin_url_env']]
            urls = {'runner': db_url(admin_url, name, job_db['runner_role'], guest[job_db['runner_password_env']],
                                     job_db['port']),
                    'admin': db_url(admin_url, name, urlsplit(admin_url).username, urlsplit(admin_url).password,
                                    job_db['port'])}
            env = env | {var: urls[who] for var, who in job_db['export'].items()}
        for step in config['prepare']:
            job.require(step['name'], mise_argv(step), env, REPO, timeout=step['timeout'], inside=True)
        if config['fixture']['env_file']:
            command, extra = write_env_file(WORK / FIXTURE_FILE, {
                k: v for k, v in env.items() if k not in CLEAN})
            job.require('fixture-environment', command, env | extra, REPO, inside=True)
        timeout = config['checks']['timeout']
        if request['operation'] == 'bisect':
            package, task = request['task'].split('#', 1)
            argv = [MISE, 'exec', '--'] + [a.replace('{task}', task).replace('{package}', package)
                                           for a in config['bisect']['argv']]
            code, _ = job.step('task-run', argv, env, REPO, timeout=min(timeout, 780), inside=True)
            if code:
                state['failed_tasks'] = [request['task']]
                raise Red(code)
        else:
            checks_env = env
            if forced:  # a forced job runs every test; a nightly also its own extras
                checks_env = env | config['cache'].get('forced_env', {}) | (config['cache'].get('nightly_env', {}) if nightly else {})
            code, _ = job.step('application-checks', ['/bin/bash', '-c', check_command(config, request['operation'])],
                               checks_env, REPO, timeout=timeout, inside=True)
            if census_name(config, request) != 'none':
                try:
                    if CACHE and state['cache'] == 'used' and code == 0 and request['operation'] in FULL_CHECKS:
                        # the remote cache may have served test tasks: their stored reports count, once checked again
                        metrics, state['failed_tasks'], hits = run_census(request, state, True, carry=True)
                        restored = restore_carried(hits) if hits else {'entries': [], 'missing': []}
                        state['metrics'], state['carried'] = merge_carried(request, metrics, hits, restored, str(REPO))
                    else:
                        state['metrics'], state['failed_tasks'] = run_census(request, state, code == 0)
                except AssertionError:
                    if not code:
                        raise  # green needs complete, consistent test evidence
            if code:
                raise Red(code)
        identity = ("import json,subprocess,sys;g=['/usr/bin/git','--no-replace-objects','-c','core.fsmonitor=false',"
                    "'rev-parse','--verify'];d={'commit':subprocess.check_output(g+['HEAD'],text=True).strip(),"
                    "'tree':subprocess.check_output(g+['HEAD^{tree}'],text=True).strip()};"
                    "assert d=={'commit':sys.argv[1],'tree':sys.argv[2]};print(json.dumps(d))")
        job.require('source-identity', ['/usr/bin/python3', '-B', '-c', identity, state['commit'], state['tree']],
                    env, REPO, inside=True)
        job.require('tracked-source-unchanged', ['/usr/bin/git', 'diff', '--exit-code', 'HEAD', '--'],
                    env, REPO, inside=True)
        state['exit_code'] = 0
    except Red as red:
        state['exit_code'] = red.code
    finally:
        if name:
            as_user(['/usr/bin/psql', '-X', '-q', '-c', f'DROP DATABASE IF EXISTS {name}'],
                    pg, REPO, 60, network=True)
        private_json(root / 'state.json', state)
        net.stop(proxies)


def build_result(root, request, config, manifest, state, seconds):
    metrics = state['metrics'] or empty_metrics()
    if request.get('unit'):  # a job that asked for other unit limits says so; every other result is unchanged
        metrics = {**metrics, 'unit': request['unit']}
    result = {'schema': 3, 'status': 'complete', 'project': config['project'],
            'required_sha256': request['required_sha256'], 'job_id': root.name, 'nonce': request['nonce'],
            'commit': manifest['commit'], 'tree': manifest['tree'], 'lock_sha256': manifest['lock_sha256'],
            'profile_sha256': request['profile_sha256'], 'operation': request['operation'],
            'runner_id': request['runner_id'], 'exit_code': state['exit_code'],
            'duration_ms': int(seconds * 1000), 'steps': state['steps'],
            'failed_tasks': state['failed_tasks'], 'metrics': metrics}
    if CACHE:  # schema 4: a cache job says how the cache served it and which reports it carried. Others stay schema 3.
        result['schema'] = 4
        result['cache'] = state.get('cache') or ('forced' if request.get('force') is True else 'unavailable')
        result['carried'] = state.get('carried', {})
    return result


def serialized(result):
    """The result exactly as it is printed for the controller, whose validator caps its size."""
    return json.dumps(result, sort_keys=True)


def fit_task_times(result):
    """Drop the optional per-task times that would push the whole result past the controller's size cap.

    task_times is measurement: the rest of the result (failed tasks and tests, the report manifest, steps)
    is what the controller needs, and a valid red result can already be most of RESULT_LIMIT. So trim from
    the fastest end until the serialized WHOLE result fits, and leave the key out if not even one entry does.
    Everything else is untouched; a result that is too big without task_times is not this function's to fix."""
    times = result['metrics'].get('task_times')
    if times is None or len(serialized(result).encode()) <= RESULT_LIMIT:
        return result
    del result['metrics']['task_times']
    for count in range(len(times), 0, -1):
        result['metrics']['task_times'] = times[:count]
        if len(serialized(result).encode()) <= RESULT_LIMIT:
            return result
    del result['metrics']['task_times']
    return result


def main(root):
    request, config = load(root)
    lock = open(LOCK_FILE, 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one guest job at a time
    began = time.monotonic()
    manifest = request['manifest']
    operation = request['operation']
    names = ci_config.step_names(config, operation)
    state = {'job_id': root.name, 'operation': operation, 'commit': manifest['commit'],
             'tree': manifest['tree'], 'steps': [], 'started': began, 'exit_code': None,
             'failed_tasks': [], 'metrics': None}
    forced = request.get('force') is True
    policy = load_policy(config['project'])
    check_services_against_policy(config, policy)  # refuse an over-asking config before any work
    guest = guest_fixture(config['project'])
    base = fixture_env(config, guest)
    job_seconds = config['limits']['job_seconds']
    job = Job(root, state, names, job_seconds - 60)
    reset_workspace()
    if CACHE:
        verify_cache_roots()  # a store the project account could write is a trust failure, not an optimisation failure
        evict_cache(root)
    raw = base64.b64decode(request['pack_base64'], validate=True)
    assert len(raw) == manifest['pack_bytes'] <= 256 * 1024 * 1024
    assert hashlib.sha256(raw).hexdigest() == manifest['pack_sha256']
    bundle = WORK / 'bundle'
    # Everything below the project's directory is written by the project account, never by root.
    user_fs('mkdirs', rel(bundle))
    user_fs('write', rel(bundle / 'manifest.json'), '600', 'excl', stdin=(json.dumps(manifest) + '\n').encode())
    user_fs('write', rel(bundle / 'source.pack'), '600', 'excl', stdin=raw)
    user_fs('write', rel(WORK / 'receiver.py'), '600', 'excl', stdin=(root / 'receiver.py').read_bytes())
    write_pins(config['toolchain']['pins'])
    private_json(root / 'state.json', state)
    services = None
    try:
        receive = ['/usr/bin/python3', '-B', str(WORK / 'receiver.py'), 'import', '--bundle', str(bundle),
                   '--destination', str(REPO), '--commit', manifest['commit'],
                   '--lockfile', config['source']['lockfile']]
        for line in config['source']['envrc_allow']:
            receive += ['--envrc-allow', line]
        imported = job.require('source-import', receive, CLEAN, WORK)
        assert json.loads(imported.read_text()) == manifest
        if config['fixture']['env_file']:
            user_fs('absent', rel(REPO / config['fixture']['env_file']))  # the fixture path must not be tracked
        # Public-network steps run with no fixture on disk, no leftover processes and loopback blocked.
        install_loopback_block(account().pw_uid)
        remove_ipc()
        job.require('toolchain-install', [MISE, 'install'], CLEAN, REPO, timeout=900, public=True)
        reap_user_processes()
        listing = job.require('toolchain-verify', [MISE, 'ls', '--current', '--json'], CLEAN, REPO, timeout=60)
        verify_pins(listing, config['toolchain']['pins'])
        run_setup_steps(job, config, base)
    except Red as red:
        state['exit_code'] = red.code
        private_json(root / 'state.json', state)
    else:
        net = network_module(root)
        proxies = []
        cache_server = None
        services = Services(config, root, policy)
        try:
            reap_stale_containers()
            services.start(root.name)
            bridges = list(services.bridges)
            if CACHE:  # after every networked step: only the no-network inside phase gets a bridge to the cache
                assert ci_config.CACHE_PORT not in [port for port, _ in bridges], 'the cache port is taken'
                cache_server = None if forced else start_cache_server(root)  # a forced job reads nothing from it
                if cache_server:
                    bridges.append((ci_config.CACHE_PORT, str(root / 'cache.sock')))
            proxies = net.start_outside(root, request['runner_id'], request['hostname'], bridges)
            runtime = {'exports': services.exports, 'ports': [port for port, _ in bridges],
                       'http': services.proof_spec(guest, job_database_info(config, guest))['http']}
            if cache_server:
                runtime['cache'] = {'port': ci_config.CACHE_PORT}
            private_json(root / 'runtime.json', runtime)
            child = subprocess.run(['/usr/bin/unshare', '--net', '/usr/bin/python3', '-B', str(root / 'worker.py'),
                                    '--inside', str(root)], env=CLEAN, cwd='/',
                                   timeout=job.remaining(job_seconds - 50), check=False)
        finally:
            net.stop(proxies)
            if cache_server:
                stop_cache_server(cache_server)
            services.stop()
        if child.returncode:
            raise RuntimeError('inside phase failed')
        state = json.loads((root / 'state.json').read_text())
    # Nothing the job started outlives it: stragglers that ignore SIGTERM would hold the unit open until
    # systemd kills it, and the controller would read that as a failed transport instead of the result.
    reap_user_processes()
    assert type(state['exit_code']) is int
    result = fit_task_times(build_result(root, request, config, manifest, state, time.monotonic() - began))
    private_json(root / 'result.json', result)
    print('CI_DESKTOP_RESULT: ' + serialized(result), flush=True)
    if CACHE and operation in FULL_CHECKS and state['exit_code'] == 0:
        # after the verdict is out, before the admission lock goes; a forced job's entries replace the store's
        promoted = promote_green_job(root, manifest, began, job_seconds, replace=True) if forced \
            else promote_green_job(root, manifest, began, job_seconds)
        print('CI_DESKTOP_PROMOTE: ' + json.dumps({'job_id': root.name, 'ok': promoted is True}, sort_keys=True), flush=True)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        if sys.argv[1] == '--inside':
            inside(Path(sys.argv[2]).resolve())
        else:
            main(Path(sys.argv[1]).resolve())
    except Exception as error:
        # Only this tool's own assertion messages are safe to show; anything else is a type name.
        note = ': ' + printable(error, 120) if isinstance(error, AssertionError) and str(error) else ''
        print('CI_DESKTOP_ERROR: ' + type(error).__name__ + note, flush=True)
        raise SystemExit(1)
