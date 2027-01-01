"""Run one check job on the desktop CI VM and validate its result.

    desktop-ci run --repo DIR --commit SHA [--operation checks|warm|bisect] [--project NAME]
                   [--require FILE] [--task PKG#TASK] [--config FILE] [--result FILE] [--lock FILE]...
                   [--force] [--no-cache]
    desktop-ci nightly --repo DIR --branch NAME --require FILE --between HH:MM-HH:MM [--project NAME] [--result FILE]
                       [--lock FILE]... [--wait-seconds N] [--hold-dir DIR]
    desktop-ci cache wipe --project NAME [--lock FILE]...
    desktop-ci logs --job JOB_ID --step STEP [--lines N] [--task PKG#TASK] [--match REGEX]
    desktop-ci config --repo DIR [--commit SHA] [--config FILE]
    desktop-ci verify-receipt --receipt FILE --require FILE --project NAME --commit SHA [--repo DIR] [--json]

`verify-receipt` is the one check a caller makes on a result file before it trusts it (receipt.py:
commit, tree, project, pin, steps, census floors; exit 0 green, 1 red, 2 usage, 3 invalid).

The project a job runs as (its guest account, policy, fixtures and cache) is
bound on the caller's side, never by the commit: --project NAME, or the
`[projects.NAME]` tables of ~/.config/desktop-ci/config.toml that map a repo
(its main checkout path, or a remote URL) to a name. A commit whose
`.desktop-ci.toml` names another project is refused.

--require FILE is a trusted required profile (JSON) the caller owns: what a
green `checks` or `warm` job must prove (phases, a minimum test count, the
test reports that must exist, no skipped critical suites). The commit's config
can narrow how checks run, never relax this; the guest enforces it, the result
echoes the file's hash, and this tool rejects a receipt that lacks the evidence.

`run` reads the project's `.desktop-ci.toml` from the commit (or --config),
packs exactly SHA's tracked tree (source.py), sends it with the guest worker
over the management route (this host -> Tailscale SSH desktop -> dedicated-key
SSH guest -> transient systemd unit), and validates the single result line
with protocol.py. It writes the validated result to --result (or prints it on
stdout) and exits:

    0  complete and green          1  complete and red (the result says why)
    3  unavailable, invalid, or indeterminate bisect (no result)
    2  usage error

A zero transport status alone is never green, and nothing here falls back to
running checks locally. `logs` prints a bounded, credential-scrubbed tail of
one step's guest-private log: the last 120 lines, or the last --lines N (at
most 2000). --task keeps only that Turbo task's lines (the `pkg:task: `
prefix, searched through the last 64 MiB of the log), and --match keeps only
the lines a regex finds. A project whose checks write a preflight history
(`census = "preflight-history"`) can read a phase's whole preflight log with
STEP preflight-lint, preflight-typecheck or preflight-test.

Jobs are serialized: this host takes a machine-wide lock plus any --lock FILE
(or DESKTOP_CI_LOCKS, colon separated) the caller names; the guest holds its
own kernel lock.

A project whose `.desktop-ci.toml` has a `[cache]` table gets a guest Turbo cache (cache-DESIGN.md) and, here, a
ledger of what the store is known to hold (ledger.py, cachejob.py). Under the locks `run` decides whether the job may
carry the test reports of cache hits or must re-execute everything ("forced"); --force forces it, and is refused for a
project with no `[cache]` table. --no-cache (or DESKTOP_CI_CACHE=off) runs the job as if the table were absent: no
server, no promote, no ledger. `nightly` (nightly.py) runs one forced job at a branch tip in a quiet window, compares it
with the cached greens, and exits 4 if they disagree. `cache wipe` also deletes the project's ledger.

Configuration (environment; ~/.config/desktop-ci/config.toml has the same keys):
    DESKTOP_CI_HOST        Tailscale SSH target of the desktop host (user@host)
    DESKTOP_CI_RUNNER_ID   The CI VM's SMBIOS UUID (pinned identity)
    DESKTOP_CI_GUEST       user@address of the guest, as the desktop reaches it
    DESKTOP_CI_HOSTNAME    The guest's hostname (checked by the worker)
    DESKTOP_CI_BROKER_DIR  Directory on the desktop (under $HOME) holding the
                           guest key and pinned known_hosts
    DESKTOP_CI_UNREACHABLE The private addresses every job must prove it cannot
                           reach, as [["IP address", port], ...] (JSON; in
                           config.toml the key is unreachable)
    BATCH_GATE_DESKTOP_HOST / _RUNNER_ID are still read as fallbacks.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import uuid

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

from . import config as project_config
from . import protocol
from . import source

HERE = Path(__file__).resolve().parent
GUEST_FILES = {'worker.py': HERE / 'guest' / 'worker.py',
               'network.py': HERE / 'guest' / 'network.py',
               'network_proof.py': HERE / 'guest' / 'network_proof.py',
               'receiver.py': HERE / 'source.py',
               'ci_config.py': HERE / 'config.py',
               'census.py': HERE / 'guest' / 'census.py',
               'userfs.py': HERE / 'guest' / 'userfs.py',
               'ipcclean.py': HERE / 'guest' / 'ipcclean.py',
               'cache_server.py': HERE / 'guest' / 'cache_server.py',
               'cache_promote.py': HERE / 'guest' / 'cache_promote.py'}
DEFAULTS = {'hostname': 'desktop-ci', 'broker_dir': 'desktop-ci-provision'}
REQUIRED = {'host': 'user@desktop-host (Tailscale SSH target)', 'runner_id': 'the guest VM product_uuid (a UUID)',
            'guest': 'user@guest-address'}
EXIT_GREEN, EXIT_RED, EXIT_USAGE, EXIT_UNAVAILABLE = 0, 1, 2, 3
TASK_ID = re.compile(r'(//|@?[a-z0-9._-]+(/[a-z0-9._-]+)?)#[a-z0-9:_-]+')
JOB_ID = re.compile(r'[0-9a-f]{32}')
STEP = re.compile(r'[a-z][a-z0-9-]{0,63}')
MAX_LOG_LINES = 2000

# Runs as root on the guest (sudo). Stores the job, then runs the worker in a
# bounded transient unit whose stdout streams back to the controller.
RECEIVE = r'''
import hashlib,json,os,re,subprocess,sys
from pathlib import Path
os.umask(0o077)
raw=sys.stdin.read(100*1024*1024+1);assert len(raw)<=100*1024*1024
request=json.loads(raw);job=request['job_id'];assert re.fullmatch('[0-9a-f]{32}',job)
unit=request.get('unit',{});assert type(unit) is dict and set(unit)<={'cpu_percent','memory_gb'},'unit limits are malformed'
cpu,memory=unit.get('cpu_percent',800),unit.get('memory_gb',14)
assert type(cpu) is int and type(memory) is int and 100<=cpu<=800 and 4<=memory<=16,'unit limits are out of range'
assert Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower()==request['runner_id']
files=request.pop('_files');assert set(files)=={'worker.py','network.py','network_proof.py','receiver.py','ci_config.py','census.py','userfs.py','ipcclean.py','cache_server.py','cache_promote.py'}
project=request['project'];assert re.fullmatch('[a-z][a-z0-9]*(-[a-z0-9]+)*',project) and len(project)<=28
import pwd,stat
account=pwd.getpwnam('ci-'+project);projects='/var/lib/desktop-ci/projects/'+project
# One job per project at a time, decided before anything below is touched and held until the unit ends (the
# descriptor is not inherited): so nothing of this project runs while tmp is healed, checked and bound.
import fcntl
lock=open('/var/lib/desktop-ci/admission-'+project+'.lock','a')
try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
except OSError:
 print('desktop-ci: a job for project '+project+' is already running',file=sys.stderr);raise SystemExit(75)
drop=['/usr/bin/setpriv','--reuid',str(account.pw_uid),'--regid',str(account.pw_gid),'--clear-groups','--no-new-privs','--bounding-set=-all']
subprocess.run(drop+['/usr/bin/kill','-KILL','-1'],check=False,stdin=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'},cwd='/')
# SysV IPC outlives processes; remove what the account left (the job unit also gets a private IPC namespace).
subprocess.run(['/usr/bin/python3','-B','-c',files['ipcclean.py'],str(account.pw_uid)],check=True,stdin=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'},cwd='/')
# The project's tmp belongs to its account and a job can replace it. It is unlinked if it is a link and created
# if it is missing by the account itself (userfs never follows a link), never by root.
for op in ('heal','mkdirs'):
 subprocess.run(['/usr/bin/setpriv','--reuid',str(account.pw_uid),'--regid',str(account.pw_gid),'--clear-groups','--no-new-privs','--bounding-set=-all','/usr/bin/python3','-B','-c',files['userfs.py'],op,projects,'tmp'],check=True,stdin=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'},cwd='/')
tmp=Path(projects)/'tmp';info=tmp.lstat()
assert stat.S_ISDIR(info.st_mode) and info.st_uid==account.pw_uid and stat.S_IMODE(info.st_mode)==0o700
assert {k:hashlib.sha256(v.encode()).hexdigest() for k,v in files.items()}==request['code_sha256']
seconds=int(request.pop('_unit_seconds'));assert 300<=seconds<=3600
base=Path('/var/lib/mindhive-ci-validation');base.mkdir(mode=0o700,exist_ok=True)
assert not base.is_symlink() and base.stat().st_uid==0 and (base.stat().st_mode&0o777)==0o700
root=base/job;root.mkdir(mode=0o700)
for name,code in files.items():
 assert isinstance(code,str) and len(code)<=200000
 compile(code,name,'exec');(root/name).write_text(code)
(root/'request.json').write_text(json.dumps(request))
with open(root/'unit-stderr.log','wb') as errors:
 r=subprocess.run(['systemd-run','--quiet','--wait','--pipe','--collect','--unit=desktop-ci-job-'+job,
  '--property=RuntimeMaxSec='+str(seconds),'--property=KillMode=control-group','--property=TimeoutStopSec=10',
  '--property=MemoryMax='+str(memory)+'G','--property=CPUQuota='+str(cpu)+'%','--property=Nice=10','--property=PrivateIPC=yes','--property=BindPaths='+str(tmp)+':/tmp',
  '/usr/bin/python3','-B',str(root/'worker.py'),str(root)],stdin=subprocess.DEVNULL,stderr=errors,
  timeout=seconds+40,check=False)
raise SystemExit(r.returncode)
'''

# Runs as root on the guest: a bounded tail of one step log, optionally one
# Turbo task's lines and a regex filter, with every fixture credential and URL
# userinfo removed. Argv: job step lines task match ('' = no filter). Step
# preflight-lint|typecheck|test reads that phase's full preflight log, found
# through the path application-checks printed, instead of a step log.
LOGS = r'''
import glob,json,os,re,sys
from pathlib import Path
job,step,count,task,match=sys.argv[1:6]
assert re.fullmatch('[0-9a-f]{32}',job) and re.fullmatch('[a-z][a-z0-9-]{0,63}',step)
count=int(count);assert 1<=count<=2000
assert not task or re.fullmatch(r'(//|@?[a-z0-9._-]+(/[a-z0-9._-]+)?)#[a-z0-9:_-]+',task)
assert len(match)<=200 and re.fullmatch('[ -~]*',match)
pattern=re.compile(match) if match else None
prefix=task.replace('#',':',1)+': ' if task else ''
log=Path('/var/lib/mindhive-ci-validation')/job/(step+'.log')
phase=re.fullmatch('preflight-(lint|typecheck|test)',step)
def preflight_text(project,runs,name):
 # The project's private /tmp is writable by its account: walk it one O_NOFOLLOW component at a time.
 assert project and re.fullmatch('[a-z][a-z0-9-]{0,27}',project)
 found=re.findall(r'/tmp/preflight-runs/([0-9]{8}T[0-9]{6}Z-[0-9]+)/'+name+r'\.log',runs)
 assert found
 flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC
 fd=os.open('/var/lib/desktop-ci/projects/'+project+'/tmp',flags|os.O_DIRECTORY)
 for part in ('preflight-runs',found[-1]):
  nxt=os.open(part,flags|os.O_DIRECTORY,dir_fd=fd);os.close(fd);fd=nxt
 leaf=os.open(name+'.log',flags,dir_fd=fd);os.close(fd)
 with os.fdopen(leaf,'rb') as f:
  assert os.fstat(f.fileno()).st_mode&0o170000==0o100000
  size=os.fstat(f.fileno()).st_size;f.seek(max(0,size-67108864));return f.read().decode('utf-8','replace')
body=None
if phase:
 runs=(log.parent/'application-checks.log').read_text('utf-8','replace')
 project=json.loads((log.parent/'request.json').read_text()).get('project')
 body=preflight_text(project,runs,phase.group(1))
else:
 assert log.is_file() and not log.is_symlink()
secrets=[]
for fixture in glob.glob('/etc/desktop-ci/fixtures/*.env')+glob.glob('/home/ci/.config/mindhive-ci/test.env'):
 for line in Path(fixture).read_text().splitlines():
  if '=' in line and not line.startswith('#'):
   value=line.split('=',1)[1]
   if len(value)>=6:secrets.append(value)
window=67108864 if prefix or pattern else 262144
if body is None:
 with log.open('rb') as f:
  f.seek(max(0,log.stat().st_size-window));body=f.read().decode('utf-8','replace')
text=body[-window:]
text=re.sub(r'\x1b\[[0-9;]*m','',text)
for value in sorted(secrets,key=len,reverse=True):text=text.replace(value,'<redacted>')
text=re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@',r'\1<redacted>@',text)
text=re.sub(r'(?i)(password|secret|token|api[_-]?key)(\s*[=:]\s*)\S+',r'\1\2<redacted>',text)
kept=[l for l in text.splitlines() if (not prefix or l.startswith(prefix)) and (not pattern or pattern.search(l))]
print('\n'.join(line[:1000] for line in kept[-count:]))
'''

# Runs on the desktop host: the dedicated guest key never leaves it, no agent
# or port forwarding, pinned guest host key.
BROKER = r'''
import subprocess,sys
from pathlib import Path
stage=Path.home()/BROKER_DIR
r=subprocess.run(['/usr/bin/ssh','-F','/dev/null','-T','-i',str(stage/'admin_ed25519'),'-o','IdentitiesOnly=yes',
 '-o','ForwardAgent=no','-o','ClearAllForwardings=yes','-o','StrictHostKeyChecking=yes',
 '-o','UserKnownHostsFile='+str(stage/'known_hosts'),'-o','BatchMode=yes','-o','ConnectTimeout=8',
 '-o','ServerAliveInterval=20','-o','ServerAliveCountMax=3',GUEST,COMMAND],
 stdin=sys.stdin,timeout=TIMEOUT,check=False)
raise SystemExit(r.returncode)
'''


# Runs as root on the guest (sudo): empties one project's cache store as that project's cache account, in an
# empty network namespace. It holds the project's admission lock (the one a job holds), so it cannot run while a
# job of that project does. Stdin: {"project", "code"} where code is cache_promote.py.
WIPE = r'''
import fcntl,json,os,pwd,re,subprocess,sys
os.umask(0o077)
request=json.loads(sys.stdin.read(1024*1024));project=request['project'];code=request['code']
assert re.fullmatch('[a-z][a-z0-9]*(-[a-z0-9]+)*',project) and len(project)<=28
assert isinstance(code,str) and len(code)<=200000;compile(code,'cache_promote.py','exec')
lock=open('/var/lib/desktop-ci/admission-'+project+'.lock','a')
try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
except OSError:
 print('desktop-ci: a job for project '+project+' is already running',file=sys.stderr);raise SystemExit(75)
account=pwd.getpwnam('cc-'+project)
assert account.pw_uid!=0 and account.pw_gid!=0 and os.getgrouplist(account.pw_name,account.pw_gid)==[account.pw_gid]
assert account.pw_shell in ('/usr/sbin/nologin','/sbin/nologin','/usr/bin/nologin','/bin/false','/usr/bin/false')
assert not any(u.pw_name.startswith('ci-') and (u.pw_uid==account.pw_uid or u.pw_gid==account.pw_gid) for u in pwd.getpwall()),'the cache account is an execution account'
store='/var/lib/desktop-ci/cache/'+project
r=subprocess.run(['/usr/bin/unshare','--net','/usr/bin/setpriv','--reuid',str(account.pw_uid),'--regid',str(account.pw_gid),'--clear-groups','--no-new-privs','--bounding-set=-all','/usr/bin/python3','-I','-B','-c',code,'wipe',json.dumps({'store':store})],stdin=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'},cwd='/',timeout=900,check=False)
raise SystemExit(r.returncode)
'''


def usage(message: str):
    print(f'desktop-ci: {message}', file=sys.stderr)
    raise SystemExit(EXIT_USAGE)


def say(message: str) -> None:
    print(f'[desktop] {message}', file=sys.stderr, flush=True)


def user_config() -> dict:
    path = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'desktop-ci' / 'config.toml'
    if path.is_file() and tomllib:
        try:
            return tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError:
            usage(f'{path} is not valid TOML')
    return {}


def normalize_remote(url: str) -> str:
    """host/owner/name for an https, ssh or scp-style remote URL."""
    text = re.sub(r'^[a-z+]+://', '', url.strip().lower())
    text = re.sub(r'^[^@/]*@', '', text)
    if ':' in text.split('/')[0]:  # scp-style host:path
        text = text.replace(':', '/', 1)
    return re.sub(r'(\.git)?/*$', '', text)


def repo_identity(repo: Path) -> tuple[Path, set[str]]:
    """The repo's main checkout path (the same for every worktree) and its normalized remotes."""
    common = source.git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()
    remotes = set()
    for name in source.git(repo, 'remote').decode().split():
        remotes.add(normalize_remote(source.git(repo, 'remote', 'get-url', name).decode().strip()))
    return Path(common).resolve().parent, remotes


def bound_project(repo: Path, flag: str | None) -> str:
    """The project this repo runs as, decided by the caller (flag or registry), never by the commit."""
    registry = user_config().get('projects', {})
    if type(registry) is not dict:
        usage('[projects] in the user config must be tables')
    try:
        root, remotes = repo_identity(repo)
    except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
        usage('--repo is not a git repository')
    matches = set()
    for name, entry in registry.items():
        if not project_config.PROJECT.fullmatch(name) or type(entry) is not dict:
            usage(f'[projects.{name}] in the user config is invalid')
        paths = {Path(p).resolve() for p in entry.get('paths', []) if type(p) is str}
        wanted = {normalize_remote(r) for r in entry.get('remotes', []) if type(r) is str}
        if root in paths or remotes & wanted:
            matches.add(name)
    if flag is not None:
        if not project_config.PROJECT.fullmatch(flag) or len(flag) > project_config.MAX_PROJECT:
            usage('--project is not a valid project name')
        if matches and matches != {flag}:
            usage(f'this repo is registered as {", ".join(sorted(matches))}, not {flag}')
        return flag
    if len(matches) != 1:
        usage('no single project is registered for this repo; pass --project NAME or add it under'
              ' [projects.NAME] in ~/.config/desktop-ci/config.toml' if not matches else
              f'this repo matches several projects: {", ".join(sorted(matches))}')
    return matches.pop()


def load_required(path: str) -> tuple[dict, str]:
    """The caller's trusted required profile and the SHA-256 of its file."""
    def strict(pairs):
        keys = [k for k, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError('duplicate key')
        return dict(pairs)
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(65537)
        if not 0 < len(raw) <= 65536:
            usage('the required profile is empty or too large')
        return project_config.validate_required(json.loads(raw, object_pairs_hook=strict)), hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, project_config.ConfigError) as exc:
        usage(f'required profile: {exc}')


def settings() -> dict[str, str]:
    """Desktop coordinates: defaults, then the user config file, then environment."""
    values = dict(DEFAULTS)
    values.update({k: v for k, v in user_config().items() if k in DEFAULTS or k in REQUIRED if type(v) is str})
    for key, names in (('host', ('DESKTOP_CI_HOST', 'BATCH_GATE_DESKTOP_HOST')),
                       ('runner_id', ('DESKTOP_CI_RUNNER_ID', 'BATCH_GATE_DESKTOP_RUNNER_ID')),
                       ('guest', ('DESKTOP_CI_GUEST',)), ('hostname', ('DESKTOP_CI_HOSTNAME',)),
                       ('broker_dir', ('DESKTOP_CI_BROKER_DIR',))):
        for name in names:
            if os.environ.get(name):
                values[key] = os.environ[name]
                break
    for key, hint in REQUIRED.items():
        if not values.get(key):
            usage(f'set {key} ({hint}) in ~/.config/desktop-ci/config.toml or the DESKTOP_CI_{key.upper()} environment variable')
    values['runner_id'] = values['runner_id'].lower()
    if not re.fullmatch(r'[a-z0-9._-]+@[a-z0-9._-]+', values['host']):
        usage('the desktop host must be user@host')
    if not re.fullmatch(r'[a-z0-9._-]+@[0-9a-z.:-]+', values['guest']):
        usage('the guest must be user@address')
    if not protocol.RUNNER_ID.fullmatch(values['runner_id']):
        usage('the runner id must be a UUID')
    if not re.fullmatch(r'[a-z0-9-]{1,63}', values['hostname']) or not re.fullmatch(r'[A-Za-z0-9._-]+', values['broker_dir']):
        usage('invalid guest hostname or broker directory')
    return values


def unreachable_targets() -> list:
    """The private addresses a job must prove it cannot reach, checked here as they are read.

    No default: an address that does not exist would count as blocked, so an invented list would prove nothing.
    Errors never show an entry."""
    text = os.environ.get('DESKTOP_CI_UNREACHABLE')
    if text:
        try:
            value = json.loads(text)
        except ValueError:
            usage('DESKTOP_CI_UNREACHABLE is not valid JSON')
    else:
        value = user_config().get('unreachable')
    if value is None:
        usage('set unreachable = [["IP address", port], ...] (what a job must not reach) as a top-level key in'
              ' ~/.config/desktop-ci/config.toml or the DESKTOP_CI_UNREACHABLE environment variable')
    try:
        return project_config.validate_unreachable(value)
    except project_config.ConfigError as exc:
        usage(str(exc))


def job_settings() -> dict:
    """settings() plus what only a job needs (`logs` and `cache wipe` run no job)."""
    return {**settings(), 'unreachable': unreachable_targets()}


def broker(conf: dict[str, str], command: str, timeout: int) -> str:
    code = (BROKER.replace('BROKER_DIR', repr(conf['broker_dir'])).replace('GUEST', repr(conf['guest']))
            .replace('COMMAND', repr(command)).replace('TIMEOUT', str(timeout)))
    compile(code, 'desktop-broker', 'exec')
    return '/usr/bin/python3 -B -c ' + shlex.quote(code)


def tailscale(host: str, remote: str, data: str | None, timeout: int,
              on_line=None) -> tuple[int, list[str]]:
    """Run REMOTE on the desktop; stream stdout lines to ON_LINE."""
    env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'USER', 'LANG', 'XDG_RUNTIME_DIR')}
    child = subprocess.Popen(['tailscale', 'ssh', host, remote], stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
    lines: list[str] = []
    # Bound the whole exchange, including a connection that goes silent.
    watchdog = threading.Timer(timeout, child.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        if data:
            child.stdin.write(data)
            child.stdin.close()
        for line in child.stdout:
            line = line.rstrip('\n')
            lines.append(line)
            if on_line:
                on_line(line)
        code = child.wait(timeout=30)
        return (124 if code < 0 else code), lines
    except (subprocess.TimeoutExpired, BrokenPipeError, OSError):
        child.kill()
        child.wait()
        return 124, lines
    finally:
        watchdog.cancel()


def load_guest_files() -> dict[str, str]:
    return {name: path.read_text() for name, path in GUEST_FILES.items()}


def profile_for(files: dict[str, str], config: dict) -> tuple[str, dict[str, str]]:
    """The worker's own profile hash, from the exact text sent (loaded the way the guest loads it)."""
    hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}
    with tempfile.TemporaryDirectory(prefix='desktop-profile-') as scratch:
        for name, text in files.items():
            (Path(scratch) / name).write_text(text)
        spec = importlib.util.spec_from_file_location('guest_profile_worker', Path(scratch) / 'worker.py')
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, scratch)
        sys.modules.pop('ci_config', None)
        try:
            spec.loader.exec_module(module)
            profile = module.profile_sha256(hashes, config['project'], config['toolchain']['pins'])
        finally:
            sys.path.remove(scratch)
            sys.modules.pop('ci_config', None)
    return profile, hashes


def resolve_commit(repo: Path, rev: str) -> str:
    if protocol.HEX40.fullmatch(rev or ''):
        return rev
    try:
        return source.git(repo, 'rev-parse', '--verify', f'{rev}^{{commit}}').decode().strip()
    except (source.SnapshotError, OSError, subprocess.TimeoutExpired):
        usage('--commit is not a commit in --repo')


def load_config(repo: Path, commit: str, override: str | None) -> tuple[dict, dict]:
    """The project's config at COMMIT (so an unpushed commit carries its own), or --config FILE.

    Returns (normalized, raw): the controller uses the normalized form; the raw
    tables are what the guest receives and validates again."""
    try:
        if override:
            text = Path(override).read_text()
        else:
            raw = source.committed_file(repo, commit, project_config.CONFIG_FILE,
                                        project_config.MAX_CONFIG_BYTES)
            if raw is None:
                usage(f'{commit[:8]} has no {project_config.CONFIG_FILE}; commit one or pass --config FILE')
            text = raw.decode('utf-8')
        raw = project_config.parse_toml(text)
        return project_config.validate(raw), raw
    except (project_config.ConfigError, source.SnapshotError, UnicodeDecodeError, OSError) as exc:
        usage(f'config: {exc}')


def lock_paths(extra: list[str]) -> list[Path]:
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'desktop-ci'
    paths = [state / 'desktop.lock']
    more = list(extra)
    for name in ('DESKTOP_CI_LOCKS', 'BATCH_GATE_DESKTOP_LOCK'):
        more += [p for p in os.environ.get(name, '').split(':') if p]
    return paths + sorted({Path(p).resolve() for p in more})


def run(args: argparse.Namespace) -> int:
    conf = job_settings()
    repo = Path(args.repo).resolve()
    commit = resolve_commit(repo, args.commit)
    bound = bound_project(repo, args.project)
    config, raw_config = load_config(repo, commit, args.config)
    if config['project'] != bound:
        usage(f'refused: {commit[:8]} says it is project {config["project"]}, but this repo is bound to {bound}')
    if getattr(args, 'no_cache', False) or os.environ.get('DESKTOP_CI_CACHE') == 'off':
        config, raw_config = dict(config), dict(raw_config)  # the Level-1 switch: a plain job, as if there were no [cache]
        config.pop('cache', None)
        raw_config.pop('cache', None)
    if getattr(args, 'force', False):
        if 'cache' not in config:
            usage('refused: --force is for a project that turned the cache on ([cache] in its .desktop-ci.toml)'
                  ' and is not switched off')
        if args.operation not in protocol.FULL_CHECK_OPERATIONS:
            usage('--force is only for checks or warm')
    required, required_sha = None, None
    if args.require and args.operation in protocol.FULL_CHECK_OPERATIONS:
        required, required_sha = load_required(args.require)
        if [p['name'] for p in config['checks']['phases']] != required['phases']:
            usage('refused: the config\'s check phases differ from the required profile\'s '
                  + ', '.join(required['phases']))
    if args.operation == 'bisect':
        if not config['bisect']:
            usage('this project defines no [bisect] command')
        if not TASK_ID.fullmatch(args.task or ''):
            usage('bisect needs --task PKG#TASK')
    elif args.task:
        usage('--task is only for bisect')
    files = load_guest_files()
    profile, hashes = profile_for(files, config)
    seconds = config['limits']['job_seconds']
    held = []
    try:
        for path in lock_paths(args.lock):
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(path, 'a')
            held.append(lock)
            say(f'waiting for the desktop lock ({path})')
            fcntl.flock(lock, fcntl.LOCK_EX)
        return run_locked(args, conf, repo, commit, config, raw_config, files, profile, hashes, seconds,
                          bound, required, required_sha)
    finally:
        for lock in held:
            lock.close()


def run_locked(args, conf, repo, commit, config, raw_config, files, profile, hashes, seconds,
               bound, required, required_sha) -> int:
    """One job, with the machine locks held. A job of a project with a [cache] table gets the ledger work around it."""
    from . import recording
    kept: list[dict] = []
    if 'cache' in config:
        from . import cachejob  # imported only here: a job without [cache] never loads it
        report = cachejob.run(args, run_job, (conf, repo, commit, config, raw_config, files, profile, hashes, seconds,
                                              bound, required, required_sha))
        code = report.exit
        if code in (EXIT_GREEN, EXIT_RED) and report.result:
            kept.append(report.result)
    else:
        code = run_job(args, conf, repo, commit, config, raw_config, files, profile, hashes, seconds,
                       bound, required, required_sha, done=kept.append)
    for result in kept:  # last, with the result written and the ledger settled: nothing depends on it
        recording.save(conf, result)
    return code


def run_job(args, conf, repo, commit, config, raw_config, files, profile, hashes, seconds,
            bound, required, required_sha, cache=None, done=None) -> int:
    """DONE, if given, gets the validated result of a green or red job, after it is written."""
    with tempfile.TemporaryDirectory(prefix='desktop-ci-') as scratch:
        bundle = Path(scratch) / 'bundle'
        try:
            manifest = source.export_snapshot(repo, commit, bundle, config['source']['lockfile'],
                                              set(config['source']['envrc_allow']))
        except (source.SnapshotError, OSError, subprocess.TimeoutExpired) as exc:
            say(f'source export refused: {exc}')
            return EXIT_UNAVAILABLE
        pack = (bundle / 'source.pack').read_bytes()
    job = cache.job_id if cache else uuid.uuid4().hex
    request = {'job_id': job, 'nonce': uuid.uuid4().hex + uuid.uuid4().hex, 'operation': args.operation,
               'task': args.task if args.operation == 'bisect' else None, 'runner_id': conf['runner_id'],
               'hostname': conf['hostname'], 'unreachable': conf['unreachable'], 'config': raw_config,
               'project': bound,
               'required': required, 'required_sha256': required_sha,
               'manifest': manifest, 'pack_base64': base64.b64encode(pack).decode('ascii'),
               'profile_sha256': profile, 'code_sha256': hashes,
               '_files': files, '_unit_seconds': seconds}
    if cache and cache.forced:
        request['force'] = True  # only for a forced job, so every other request is unchanged
        if getattr(args, 'nightly', False) is True:
            request['nightly'] = True  # only for the nightly's job, which is always forced
    unit = project_config.unit_limits(config)
    if unit:
        request['unit'] = unit  # only for a config that asks for other limits, so every other request is unchanged
    expected = {'job_id': job, 'nonce': request['nonce'], 'commit': manifest['commit'],
                'tree': manifest['tree'], 'lock_sha256': manifest['lock_sha256'],
                'profile_sha256': profile, 'operation': args.operation, 'runner_id': conf['runner_id'],
                'step_names': project_config.step_names(config, args.operation),
                'project': bound, 'required': required, 'required_sha256': required_sha,
                'census_required': required is not None or config['checks']['census'] != 'none'}
    if cache:
        expected.update(schema=protocol.SCHEMA_CACHE, force=cache.forced)
        if request.get('nightly') is True:
            expected['nightly'] = True
    if unit:
        expected['unit'] = unit
    say(f'job {job}: {bound} {args.operation}{" " + args.task if args.task else ""} at {commit[:8]}'
        + (f' (unit {", ".join(f"{name}={value}" for name, value in unit.items())})' if unit else ''))

    def progress(line: str) -> None:
        if line.startswith('CI_DESKTOP_STAGE: '):
            say(f'job {job[:8]}: {line.split(": ", 1)[1]}')
        elif line.startswith('CI_DESKTOP_ERROR: '):
            say(f'job {job[:8]}: guest error {line.split(": ", 1)[1][:80]}')

    if cache and cache.gate:  # a caller with a deadline (nightly) is asked once more, right before the job is sent
        refusal = cache.gate()
        if refusal:
            cache.refused = refusal
            say(f'job {job}: not dispatched ({refusal})')
            return EXIT_UNAVAILABLE
    remote = broker(conf, 'sudo /usr/bin/python3 -B -c ' + shlex.quote(RECEIVE), seconds + 60)
    status, lines = tailscale(conf['host'], remote, json.dumps(request), seconds + 90, progress)
    results = [line.split(': ', 1)[1] for line in lines if line.startswith('CI_DESKTOP_RESULT: ')]
    try:
        if len(results) != 1:
            raise protocol.ResultError('No single result line')
        result = protocol.validate_result(results[0].encode(), expected, status)
    except protocol.ResultError as exc:
        say(f'job {job}: unavailable or invalid ({exc}; transport exit {status})')
        return EXIT_UNAVAILABLE
    if cache:
        cache.record(result, lines)  # the validated result, and whether the guest confirmed its promote
    if args.operation == 'bisect' and result['exit_code'] != 0:
        failed_step = result['steps'][-1]['name']
        # Setup/fixture errors and timeout/signal exits are not evidence that
        # the requested task regressed, even when the receipt itself is valid.
        if failed_step != 'task-run' or result['exit_code'] >= 124:
            say(f'job {job}: indeterminate at {failed_step} (exit {result["exit_code"]}); bisect stopped')
            return EXIT_UNAVAILABLE
    if args.result:
        with open(args.result, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as out:
            json.dump(result, out, sort_keys=True)
            out.write('\n')
    else:
        print(json.dumps(result, sort_keys=True), flush=True)
    if done:
        done(result)
    metrics = result['metrics']
    if result['exit_code'] == 0:
        detail = ''
        if args.operation != 'bisect' and metrics['lint_s'] is not None:
            detail = (f' (lint {metrics["lint_s"]}s, typecheck {metrics["typecheck_s"]}s, tests {metrics["test_s"]}s,'
                      f' {metrics["tests_passed"]} passed)')
        say(f'job {job}: GREEN in {result["duration_ms"] // 1000}s{detail}')
        return EXIT_GREEN
    failed_step = result['steps'][-1]['name']
    say(f'job {job}: RED at {failed_step} (exit {result["exit_code"]}); failed tasks:'
        f' {", ".join(result["failed_tasks"]) or "none"}; logs: desktop-ci logs --job {job} --step {failed_step}')
    return EXIT_RED


def cache_wipe(args: argparse.Namespace) -> int:
    """Empty a project's guest Turbo cache store (`desktop-ci cache wipe --project P`)."""
    conf = settings()
    if not project_config.PROJECT.fullmatch(args.project) or len(args.project) > project_config.MAX_CACHE_PROJECT:
        usage('--project must be a project name of at most %d characters' % project_config.MAX_CACHE_PROJECT)
    held = []
    try:
        for path in lock_paths(args.lock):  # the same machine-wide locks a job takes, in the same order
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(path, 'a')
            held.append(lock)
            say(f'waiting for the desktop lock ({path})')
            fcntl.flock(lock, fcntl.LOCK_EX)
        from . import ledger
        try:  # the ledger goes before the store, so a wipe that stops half way leaves "no ledger", which forces
            if ledger.remove(args.project):
                say(f'cache wipe for {args.project}: the ledger was removed')
        except ledger.LedgerError as error:
            say(f'cache wipe for {args.project}: {error}')
            return EXIT_UNAVAILABLE
        request = {'project': args.project, 'code': GUEST_FILES['cache_promote.py'].read_text()}
        command = broker(conf, 'sudo /usr/bin/python3 -B -c ' + shlex.quote(WIPE), 1000)
        status, lines = tailscale(conf['host'], command, json.dumps(request), 1060)
    finally:
        for lock in held:
            lock.close()
    answer = None
    for line in lines:
        try:
            answer = json.loads(line)
        except ValueError:
            continue
    if status != 0 or type(answer) is not dict or type(answer.get('removed')) is not int:
        say(f'cache wipe for {args.project} did not finish (transport exit {status})')
        return EXIT_UNAVAILABLE
    say(f'cache wipe for {args.project}: {answer["removed"]} files removed')
    print(json.dumps({'project': args.project, 'removed': answer['removed']}, sort_keys=True))
    return EXIT_GREEN


def logs(args: argparse.Namespace) -> int:
    conf = settings()
    if not JOB_ID.fullmatch(args.job) or not STEP.fullmatch(args.step):
        usage('logs needs a job id and a step name')
    if not 1 <= args.lines <= MAX_LOG_LINES:
        usage(f'--lines must be 1 to {MAX_LOG_LINES}')
    if args.task and not TASK_ID.fullmatch(args.task):
        usage('--task must be PKG#TASK')
    try:
        if len(args.match) > 200 or not re.fullmatch('[ -~]*', args.match):
            raise ValueError
        re.compile(args.match)
    except (re.error, ValueError):
        usage('--match must be a printable regex of at most 200 characters')
    command = 'sudo /usr/bin/python3 -B -c ' + shlex.quote(LOGS) + ' ' + ' '.join(
        shlex.quote(part) for part in (args.job, args.step, str(args.lines), args.task or '', args.match))
    status, lines = tailscale(conf['host'], broker(conf, command, 60), None, 90)
    print('\n'.join(lines))
    return 0 if status == 0 else EXIT_UNAVAILABLE


def show_config(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    commit = resolve_commit(repo, args.commit)
    config, _ = load_config(repo, commit, args.config)
    print(json.dumps({'config': config, 'config_sha256': project_config.config_sha256(config),
                      'steps': {op: project_config.step_names(config, op)
                                for op in project_config.OPERATIONS if op != 'bisect' or config['bisect']}},
                     indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['verify-receipt']:  # its own parser: exactly one stderr line on every exit
        from . import receipt
        return receipt.main(argv[1:])
    if argv[:1] == ['nightly']:
        from . import nightly
        return nightly.main(argv[1:])
    parser = argparse.ArgumentParser(prog='desktop-ci', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='action', required=True)
    job = commands.add_parser('run', help='run a job for one commit and validate its result')
    job.add_argument('--repo', default='.')
    job.add_argument('--commit', required=True)
    job.add_argument('--operation', default='checks', choices=project_config.OPERATIONS)
    job.add_argument('--task')
    job.add_argument('--project', help='the project this repo runs as (default: the user config registry)')
    job.add_argument('--require', help='a trusted required-profile JSON a green checks/warm result must satisfy')
    job.add_argument('--config', help='use this config file instead of the commit\'s .desktop-ci.toml')
    job.add_argument('--result', help='write the validated result here (default: print it on stdout)')
    job.add_argument('--lock', action='append', default=[], help='an extra lock file to hold (repeatable)')
    job.add_argument('--force', action='store_true', help='re-execute everything (a project with a [cache] table only)')
    job.add_argument('--no-cache', action='store_true', help='run as if the project had no [cache] table (or DESKTOP_CI_CACHE=off)')
    tail = commands.add_parser('logs', help='a scrubbed tail of one step\'s guest log')
    tail.add_argument('--job', required=True)
    tail.add_argument('--step', required=True)
    tail.add_argument('--lines', type=int, default=120)
    tail.add_argument('--task')
    tail.add_argument('--match', default='')
    conf = commands.add_parser('config', help='validate a project config and print its steps')
    conf.add_argument('--repo', default='.')
    conf.add_argument('--commit', default='HEAD')
    conf.add_argument('--config')
    cache = commands.add_parser('cache', help='manage the guest Turbo cache')
    cache_actions = cache.add_subparsers(dest='cache_action', required=True)
    wipe = cache_actions.add_parser('wipe', help='empty one project\'s cache store on the guest')
    wipe.add_argument('--project', required=True)
    wipe.add_argument('--lock', action='append', default=[], help='an extra lock file to hold (repeatable)')
    commands.add_parser('nightly', add_help=False, help='a forced cold job at a branch tip, compared with the cached greens')
    commands.add_parser('verify-receipt', add_help=False,
                        help='is this result file a valid green receipt for a commit? (see verify-receipt --help)')
    args = parser.parse_args(argv)
    if args.action == 'cache':
        return cache_wipe(args)
    return {'run': run, 'logs': logs, 'config': show_config}[args.action](args)


if __name__ == '__main__':
    raise SystemExit(main())
