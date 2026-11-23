"""SysV IPC objects outlive their processes, so a job's leftovers must not reach the next job: each job
gets its own IPC namespace, and whatever the project's account owns is removed before any networked step."""
from __future__ import annotations

import inspect
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from desktop_ci import config, remote
from tests.helpers import ROOT, load_module, load_worker

IPCCLEAN = ROOT / 'desktop_ci' / 'guest' / 'ipcclean.py'
ipcclean = load_module('ipcclean_under_test', IPCCLEAN) if IPCCLEAN.exists() else None

SHM = '''       key      shmid perms                  size  cpid  lpid nattch   uid   gid  cuid  cgid      atime      dtime      ctime                   rss                  swap
         0          7  600                  4096   100     0      0  2001  2001  2001  2001          0          0          1                     0                     0
         0          8  600                  4096   101     0      0  1000  1000  1000  1000          0          0          1                     0                     0
         0          9  666                  4096   102     0      0  1000  1000  2001  2001          0          0          1                     0                     0
'''
MSG = '''       key      msqid perms      cbytes       qnum lspid lrpid   uid   gid  cuid  cgid      stime      rtime      ctime
         0          3  600           0          0     0     0  2001  2001  2001  2001          0          0          1
'''
SEM = '''       key      semid perms      nsems   uid   gid  cuid  cgid      otime      ctime
         0          5  600          1  2001  2001  2001  2001          0          1
         0          6  600          1  1000  1000  1000  1000          0          1
'''


class IpcClean(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(ipcclean, 'desktop_ci/guest/ipcclean.py is missing')
        temp = tempfile.TemporaryDirectory(prefix='desktop-ipc-test-')
        self.addCleanup(temp.cleanup)
        self.proc = Path(temp.name)
        for name, text in (('shm', SHM), ('msg', MSG), ('sem', SEM)):
            (self.proc / name).write_text(text)
        self.removed = []

    def fake_ipcrm(self, argv, **kwargs):
        flag, ident = argv[1], argv[2]
        self.removed.append((flag, ident))
        name = {'-m': 'shm', '-q': 'msg', '-s': 'sem'}[flag]
        path = self.proc / name
        lines = path.read_text().splitlines(keepends=True)
        path.write_text(''.join(line for i, line in enumerate(lines) if i == 0 or line.split()[1] != ident))
        return subprocess.CompletedProcess(argv, 0)

    def test_every_object_the_account_owns_or_created_is_removed_and_nobody_elses(self):
        with patch.object(ipcclean.subprocess, 'run', side_effect=self.fake_ipcrm):
            ipcclean.remove_owned(2001, proc=str(self.proc))
        # 7 (owner), 9 (created by the account, owned by another uid), the queue and the semaphore; not 8 or 6.
        self.assertCountEqual(self.removed, [('-m', '7'), ('-m', '9'), ('-q', '3'), ('-s', '5')])
        self.assertCountEqual(ipcclean.owned(1000, proc=str(self.proc)), [('shm', '8'), ('sem', '6')])

    def test_it_refuses_when_an_object_cannot_be_removed(self):
        with patch.object(ipcclean.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                self.assertRaisesRegex(ipcclean.IpcError, 'could not remove'):
            ipcclean.remove_owned(2001, proc=str(self.proc))

    def test_an_unreadable_listing_is_an_error_not_an_empty_answer(self):
        (self.proc / 'shm').unlink()
        with self.assertRaises(ipcclean.IpcError):
            ipcclean.owned(2001, proc=str(self.proc))
        (self.proc / 'shm').write_text('garbage\nnot columns\n')
        with self.assertRaises(ipcclean.IpcError):
            ipcclean.owned(2001, proc=str(self.proc))


class WhereItRuns(unittest.TestCase):
    def test_the_job_unit_has_its_own_ipc_namespace_that_every_phase_inherits(self):
        self.assertIn('--property=PrivateIPC=yes', remote.RECEIVE)
        worker = inspect.getsource(load_worker())
        self.assertNotRegex(worker, r'--ipc\b|CLONE_NEWIPC')  # nothing in the job leaves it

    def test_the_worker_removes_the_accounts_ipc_before_the_first_networked_step(self):
        worker = load_worker()
        main = inspect.getsource(worker.main)
        self.assertLess(main.index('remove_ipc('), main.index("'toolchain-install'"))
        with patch.object(worker, 'account', return_value=type('A', (), {'pw_uid': 2001})()), \
                patch.object(worker.ipcclean, 'remove_owned') as removal:
            worker.remove_ipc()
        removal.assert_called_once_with(2001)

    def test_the_helper_ships_with_the_job(self):
        self.assertIn('ipcclean.py', remote.GUEST_FILES)
        self.assertIn('ipcclean.py', load_worker().FILES)
        self.assertIn("'ipcclean.py'", remote.RECEIVE)

    def test_admission_lock_then_kill_then_ipc_then_heal_then_bind(self):
        receive = remote.RECEIVE
        markers = ('LOCK_NB', "'-KILL'", "files['ipcclean.py']", "'heal'", "'mkdirs'", 'tmp.lstat()', 'BindPaths')
        order = [receive.index(marker) for marker in markers]
        self.assertEqual(order, sorted(order), 'lock, stop the project, clear IPC, heal, check, then bind')
        self.assertNotIn('lock.close()', receive)  # held until systemd-run returns
        self.assertRegex(receive, r'admission-')

    def unit_limits_of(self, request):
        lines = remote.RECEIVE.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith('unit=request'))
        block = '\n'.join(lines[start:start + 3])
        names = {'request': request}
        exec(block, names)
        return names['cpu'], names['memory']

    def test_the_job_unit_gets_800_percent_and_14g_unless_the_request_asks_for_other_limits(self):
        self.assertEqual(self.unit_limits_of({}), (800, 14))
        self.assertEqual(self.unit_limits_of({}), tuple(config.UNIT_DEFAULTS.values()))
        self.assertEqual(self.unit_limits_of({'unit': {'cpu_percent': 400}}), (400, 14))
        self.assertEqual(self.unit_limits_of({'unit': {'cpu_percent': 100, 'memory_gb': 16}}), (100, 16))
        self.assertIn("'--property=MemoryMax='+str(memory)+'G','--property=CPUQuota='+str(cpu)+'%'", remote.RECEIVE)
        self.assertNotRegex(remote.RECEIVE, r'MemoryMax=\d|CPUQuota=\d')

    def test_out_of_range_or_malformed_unit_limits_are_refused_before_anything_on_the_guest_is_touched(self):
        for unit in ({'cpu_percent': 99}, {'cpu_percent': 801}, {'cpu_percent': 0}, {'cpu_percent': '800'}, {'cpu_percent': 800.0},
                     {'cpu_percent': True}, {'cpu_percent': None}, {'memory_gb': 3}, {'memory_gb': 17}, {'memory_gb': '14'},
                     {'cores': 8}, [], 800, None):
            with self.subTest(unit=unit), self.assertRaises(AssertionError):
                self.unit_limits_of({'unit': unit})
        for later in ("/sys/class/dmi/id/product_uuid", 'LOCK_NB', "'-KILL'", "files['ipcclean.py']", 'mkdirs', 'systemd-run'):
            self.assertLess(remote.RECEIVE.index("unit=request"), remote.RECEIVE.index(later), later)


if __name__ == '__main__':
    unittest.main()
