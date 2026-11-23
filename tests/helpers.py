"""Shared fixtures: the guest worker loaded the way the guest loads it, and a git fixture repo."""
from __future__ import annotations

import contextlib
import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop_ci import config as project_config  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_worker(name='guest_worker_under_test'):
    # The guest ships these modules beside the worker under these names.
    sys.modules['ci_config'] = project_config
    load_module('census', ROOT / 'desktop_ci' / 'guest' / 'census.py')
    load_module('userfs', ROOT / 'desktop_ci' / 'guest' / 'userfs.py')
    load_module('ipcclean', ROOT / 'desktop_ci' / 'guest' / 'ipcclean.py')
    spec = importlib.util.spec_from_file_location(name, ROOT / 'desktop_ci' / 'guest' / 'worker.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def as_current_user(worker):
    """Run the worker's 'as the project user' commands as this user, with no setpriv/unshare/root.

    The property under test is *what* the worker asks the project user to do; the
    privilege drop itself is exercised on the guest."""
    account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    with patch.object(worker, 'account', return_value=account), \
            patch.object(worker, 'drop_privileges', lambda network: []), \
            patch.object(worker, 'verify_project_roots'), \
            patch.object(worker, 'reap_user_processes'), \
            patch.object(worker, 'SHARED_SCRATCH', ()), \
            patch.object(worker.os, 'chown', side_effect=AssertionError('root chowned a path')):
        yield account


def sample_config(**overrides):
    """A small valid config: one fail-fast phase set that needs a preflight history census."""
    raw = {'version': 1, 'project': 'demo',
           'toolchain': {'pins': {'node': '24.19.0'}},
           'env': {'NODE_ENV': 'test'},
           'setup': [{'name': 'install', 'run': ['pnpm', 'install'], 'network': True}],
           'checks': {'census': 'preflight-history', 'phase': [
               {'name': 'lint', 'run': ['bash', 'scripts/preflight.sh', '--no-build', '--lint-only'],
                'warm_run': ['bash', 'scripts/preflight.sh', '--all', '--no-build', '--lint-only']},
               {'name': 'typecheck', 'run': ['bash', 'scripts/preflight.sh', '--no-build', '--typecheck-only'],
                'warm_run': ['bash', 'scripts/preflight.sh', '--all', '--no-build', '--typecheck-only']},
               {'name': 'test', 'run': ['bash', 'scripts/preflight.sh', '--no-build', '--test-only'],
                'warm_run': ['bash', 'scripts/preflight.sh', '--all', '--no-build', '--test-only']}]},
           'bisect': {'run': ['pnpm', 'exec', 'turbo', 'run', '{task}', '--filter={package}']}}
    raw.update(overrides)
    return project_config.validate(raw)
