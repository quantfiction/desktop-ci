"""A scripted guest for `worker.main()`: it records what the worker asks of the guest, and nothing runs.

The worker is loaded from a FILE, so the same scenario can be played against the worker as it is now and against
the worker as it was before the cache existed (`git show <base>:desktop_ci/guest/worker.py`). Every step the worker
would run, with its exact argv, environment, working directory, timeout and network mode, every change it asks the
project account to make, every bridge it starts, the runtime file, the printed result line and the result file are
recorded and compared.

    python3 -m tests.inert_harness BASE_WORKER.py > tests/golden/inert-worker-trace.json   # record a trace

`tests/test_cache_inert.py` holds the recorded base trace and checks that the current worker gives the same one
for every project that has not turned the cache on.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from tests.helpers import ROOT, load_module, project_config, sample_config

JOB = '1' * 32
COMMIT, TREE = 'c' * 40, 'd' * 40
PROFILE = 'a' * 64
UNREACHABLE = [['192.0.2.1', 22], ['198.51.100.1', 22], ['203.0.113.1', 22]]  # documentation ranges
NO_POLICY = {'persistent_ports': [], 'postgres_majors': []}


def scenarios():
    argus = project_config.parse((ROOT / 'tests' / 'fixtures' / 'argus.desktop-ci.toml').read_text())
    argus_real = project_config.parse((ROOT / 'tests' / 'fixtures' / 'argus.desktop-ci.toml').read_text())
    return {
        'argus-example-green': {'config': argus, 'operation': 'checks', 'exit': 0, 'policy': NO_POLICY},
        'argus-example-red': {'config': argus, 'operation': 'checks', 'exit': 1, 'policy': NO_POLICY},
        'argus-example-warm': {'config': argus, 'operation': 'warm', 'exit': 0, 'policy': NO_POLICY},
        # The real Argus config (frozen copy of its .desktop-ci.toml: preflight-history census, 4 setup steps).
        'argus-real-green': {'config': argus_real, 'operation': 'checks', 'exit': 0, 'policy': NO_POLICY},
        'argus-real-red': {'config': argus_real, 'operation': 'checks', 'exit': 1, 'policy': NO_POLICY},
        'preflight-census-green': {'config': sample_config(), 'operation': 'checks', 'exit': 0, 'policy': NO_POLICY},
        'preflight-census-red': {'config': sample_config(), 'operation': 'checks', 'exit': 1, 'policy': NO_POLICY},
        'preflight-census-warm': {'config': sample_config(), 'operation': 'warm', 'exit': 0, 'policy': NO_POLICY},
        'preflight-census-bisect': {'config': sample_config(), 'operation': 'bisect', 'exit': 0, 'policy': NO_POLICY,
                                    'task': '@s/web#test'},
        'tcp-services-green': {'config': sample_config(service=[{'kind': 'tcp', 'ports': [6335, 6336]}]),
                               'operation': 'checks', 'exit': 0,
                               'policy': {'persistent_ports': [6335, 6336], 'postgres_majors': []}},
    }


class Timeline:
    """A patch that is built with the trace's event list, so a fake can record where in the job it was called."""

    def __init__(self, make):
        self.make = make


def load_worker_file(path, name):
    """The worker module loaded from PATH, with its sibling modules registered as the guest names them."""
    sys.modules['ci_config'] = project_config
    for module in ('census', 'userfs', 'ipcclean'):
        load_module(module, ROOT / 'desktop_ci' / 'guest' / f'{module}.py')
    return load_module(name, Path(path))


def proof_answer(env):
    spec = json.loads(env['DESKTOP_CI_PROOF'])
    return {'tcpReachable': sorted(spec['tcp']), 'httpOk': len(spec['http']), 'pgRunnerNonSuperuser': bool(spec['pg_runner']),
            'blockedTargets': 4 + len(spec['unreachable']), 'dockerSocketDenied': True, 'noCapabilities': True, 'noSupplementalGroups': True,
            'noNewPrivileges': True}


def run_job(worker_file, scenario, scratch, patches=None, name='scripted_worker'):
    """Play SCENARIO through `main()` of the worker in WORKER_FILE. Returns the trace (a JSON-serializable dict)."""
    worker = load_worker_file(worker_file, name)
    scratch = Path(scratch)
    root = scratch / JOB
    root.mkdir(mode=0o700)
    for shipped in ('network_proof.py', 'receiver.py'):
        (root / shipped).write_text('# ' + shipped + '\n')
    worker.GATE_HOME = scratch / 'gate'
    worker.LOCK_FILE = str(scratch / 'job.lock')
    config, events, operation = scenario['config'], [], scenario['operation']
    pack = b'pack-bytes'
    manifest = {'commit': COMMIT, 'tree': TREE, 'lock_sha256': 'e' * 64, 'pack_bytes': len(pack),
                'pack_sha256': hashlib.sha256(pack).hexdigest()}
    request = {'job_id': JOB, 'nonce': 'b' * 64, 'operation': operation, 'task': scenario.get('task'),
               'runner_id': '12345678-1234-1234-1234-123456789abc', 'hostname': 'scripted', 'config': {},
               'unreachable': scenario.get('unreachable', UNREACHABLE),
               'project': config['project'], 'required': scenario.get('required'),
               'required_sha256': 'f' * 64 if scenario.get('required') else None, 'manifest': manifest,
               'pack_base64': base64.b64encode(pack).decode(), 'profile_sha256': PROFILE, 'code_sha256': {}}

    if scenario.get('force'):  # the controller sends `force: true` only for a forced job
        request['force'] = True
    if scenario.get('nightly'):
        request['nightly'] = True

    def fake_load(job_root):
        if hasattr(worker, 'configure_for'):
            worker.configure_for(config, PROFILE)
        else:
            worker.configure_workspace(config['project'], PROFILE)
        return request, config

    def record(label, result=None):
        def recorder(*args, **kwargs):
            events.append([label, [str(a) for a in args], {k: str(v) for k, v in sorted(kwargs.items())}])
            return result
        return recorder

    def fake_step(job, step_name, command, env, cwd, timeout=180, public=False, inside=False):
        assert step_name == job.names[len(job.state['steps'])], 'the step order differs from the config'
        events.append(['step', step_name, list(command), dict(env), str(cwd), timeout, public, inside])
        log = job.root / (step_name + '.log')
        text = ''
        if step_name == 'source-import':
            text = json.dumps(manifest)
        elif step_name == 'network-proof':
            text = json.dumps(proof_answer(env))
        log.write_text(text)
        code = scenario['exit'] if step_name in ('application-checks', 'task-run') else 0
        job.state['steps'].append({'name': step_name, 'exit_code': code, 'duration_ms': 0})
        worker.private_json(job.root / 'state.json', job.state)
        return code, log

    class FakeNetwork:
        def start_outside(self, job_root, runner, hostname, bridges):
            events.append(['bridges-outside', [list(map(str, bridge)) for bridge in bridges]])
            return ['proxy']

        def start_inside(self, job_root, runner, hostname, ports):
            events.append(['bridges-inside', list(ports)])
            return []

        def stop(self, children):
            events.append(['bridges-stop', len(children)])

    def fake_run(argv, **kwargs):
        assert '--inside' in argv, 'the scripted guest only expects the inside phase: ' + ' '.join(map(str, argv))
        events.append(['inside-run', list(map(str, argv)), {k: v for k, v in sorted(kwargs.items()) if k != 'timeout'}])
        worker.inside(Path(argv[-1]))
        return subprocess.CompletedProcess(argv, 0)

    metrics = {**worker.empty_metrics(), 'lint_s': 1, 'typecheck_s': 1, 'test_s': 1, 'tests_passed': 5}
    stack = [patch.object(worker, 'load', fake_load),
             patch.object(worker, 'load_policy', lambda project: dict(scenario['policy'])),
             patch.object(worker, 'guest_fixture', lambda project: {}),
             patch.object(worker, 'account', lambda: SimpleNamespace(pw_uid=1234, pw_gid=1234)),
             patch.object(worker, 'reset_workspace', record('reset_workspace')),
             patch.object(worker, 'user_fs', lambda *args, stdin=None: events.append(['user_fs', [str(a) for a in args],
                                                                                     hashlib.sha256(stdin or b'').hexdigest()])),
             patch.object(worker, 'write_pins', record('write_pins')),
             patch.object(worker, 'install_loopback_block', record('install_loopback_block')),
             patch.object(worker, 'remove_ipc', record('remove_ipc')),
             patch.object(worker, 'reap_user_processes', record('reap_user_processes')),
             patch.object(worker, 'reap_stale_containers', record('reap_stale_containers')),
             patch.object(worker, 'verify_pins', record('verify_pins')),
             patch.object(worker, 'run_census', lambda req, state, green, carry=False:
                          (dict(metrics), [], []) if carry else (dict(metrics), [])),
             patch.object(worker, 'network_module', lambda job_root: FakeNetwork()),
             patch.object(worker.Job, 'step', fake_step),
             patch.object(worker.subprocess, 'run', fake_run)]
    for target, replacement in (patches or {}).items():
        stack.append(patch.object(worker, target, replacement.make(events) if isinstance(replacement, Timeline)
                                  else replacement))
    out = io.StringIO()
    with contextlib.ExitStack() as scope:
        for item in stack:
            scope.enter_context(item)
        scope.enter_context(contextlib.redirect_stdout(out))
        worker.main(root)
    results = [line.split(': ', 1)[1] for line in out.getvalue().splitlines() if line.startswith('CI_DESKTOP_RESULT: ')]
    files = {name: (root / name).read_text() for name in ('runtime.json', 'result.json') if (root / name).exists()}
    return normalize({'events': events, 'stdout': out.getvalue().splitlines(), 'results': results,
                      'files': files, 'root_files': sorted(p.name for p in root.iterdir())}, scratch)


def normalize(trace, scratch):
    """Make a trace comparable: the scratch path is a placeholder and durations are zero."""
    text = json.dumps(trace, sort_keys=True, default=str).replace(str(scratch), '<scratch>')
    trace = json.loads(text)

    def zero(node):
        if isinstance(node, dict):
            return {key: (0 if key == 'duration_ms' else zero(value)) for key, value in node.items()}
        if isinstance(node, list):
            return [zero(item) for item in node]
        return node

    def reparse(value):
        try:
            return json.dumps(zero(json.loads(value)), sort_keys=True)
        except (TypeError, ValueError):
            return value

    trace = zero(trace)
    trace['results'] = [reparse(r) for r in trace['results']]
    trace['stdout'] = [('CI_DESKTOP_RESULT: ' + reparse(line.split(': ', 1)[1])) if line.startswith('CI_DESKTOP_RESULT: ') else line
                       for line in trace['stdout']]
    trace['files'] = {name: reparse(value) for name, value in trace['files'].items()}
    return trace


def record_all(worker_file):
    traces = {}
    for name, scenario in scenarios().items():
        with tempfile.TemporaryDirectory(prefix='desktop-inert-') as scratch:
            traces[name] = run_job(worker_file, scenario, scratch)
    return traces


if __name__ == '__main__':
    print(json.dumps(record_all(sys.argv[1]), indent=1, sort_keys=True))
