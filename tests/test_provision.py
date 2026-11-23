"""guest/provision.sh runs as root against directories a CI job can write to: it may create the
root-owned parents and each project's own 0700 directory, and nothing beneath it."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from desktop_ci import remote
from tests.helpers import ROOT

PROVISION = ROOT / 'guest' / 'provision.sh'


class Layout(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-provision-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.me = subprocess.run(['id', '-un'], capture_output=True, text=True, check=True).stdout.strip()
        self.victim = self.root / 'victim'  # stands for a root-owned directory an attacker wants chowned
        self.victim.mkdir(mode=0o711)
        (self.victim / 'precious').write_text('keep')
        self.layout = self.root / 'desktop-ci'

    def provision(self, project='demo'):
        """Run the script's layout step as this user, standing in for root and for the project account."""
        script = f'PROVISION_LIB_ONLY=1 . {PROVISION}; ensure_layout {self.layout} {project} {self.me} {self.me}'
        return subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60)

    def snapshot(self):
        info = self.victim.stat()
        return (info.st_mode, info.st_uid, info.st_mtime_ns, sorted(p.name for p in self.victim.iterdir()),
                (self.victim / 'precious').read_text())

    def test_it_creates_the_root_owned_parents_and_the_private_project_directory_only(self):
        done = self.provision()
        self.assertEqual(done.returncode, 0, done.stderr)
        project = self.layout / 'projects' / 'demo'
        self.assertEqual(oct(project.stat().st_mode & 0o777), '0o700')
        self.assertEqual(oct((self.layout / 'projects').stat().st_mode & 0o777), '0o755')
        self.assertEqual(list(project.iterdir()), [])  # `tmp`, `home` and the rest are made as the account, by a job
        self.assertEqual(self.provision().returncode, 0)  # idempotent

    def test_a_planted_tmp_symlink_is_refused_and_its_target_untouched(self):
        self.assertEqual(self.provision().returncode, 0)
        before = self.snapshot()
        (self.layout / 'projects' / 'demo' / 'tmp').symlink_to(self.victim, target_is_directory=True)
        done = self.provision()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('symlink', done.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue((self.layout / 'projects' / 'demo' / 'tmp').is_symlink())  # reported, not followed or replaced

    def test_a_non_directory_at_tmp_is_refused_too(self):
        self.assertEqual(self.provision().returncode, 0)
        (self.layout / 'projects' / 'demo' / 'tmp').write_text('x')
        done = self.provision()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a directory', done.stderr)

    def test_a_symlinked_project_directory_or_parent_is_refused_and_untouched(self):
        for relative in ('projects/demo', 'projects'):
            with self.subTest(replaced=relative):
                path = self.layout / relative
                if path.exists():
                    subprocess.run(['rm', '-rf', str(self.layout)], check=True)
                (self.layout / 'projects').mkdir(parents=True, mode=0o755) if relative == 'projects/demo' else self.layout.mkdir()
                path.symlink_to(self.victim, target_is_directory=True)
                before = self.snapshot()
                done = self.provision()
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(self.snapshot(), before)

    def test_an_existing_directory_that_drifted_is_reported_not_repaired_by_following_anything(self):
        self.assertEqual(self.provision().returncode, 0)
        (self.layout / 'projects' / 'demo').chmod(0o777)
        done = self.provision()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('mode', done.stderr)


class StaticGuard(unittest.TestCase):
    def test_provision_never_writes_beneath_a_project_directory(self):
        """Root may name `$ROOT/projects/$project` itself and, to look at it, a path below (`[ -L ... ]`,
        `[ -d ... ]`, an echo, or the home path `useradd --no-create-home` records); no command may create, change or remove anything there (the account's own
        areas are made by userfs, as the account)."""
        deeper = re.compile(r'projects/\$\{?(project|root)?\}?\S*|\$root/projects/\$project/\S')
        read_only = re.compile(r'^\s*(if )?\[ (! )?-[LedfsS] "[^"]+" \]( &&|;| \|\||$)|^\s*echo |^\s*useradd .*--no-create-home |^\s*\[ -e "[^"]+" \] && \[ ! -d')
        for number, line in enumerate(PROVISION.read_text().splitlines(), 1):
            code = line.split('#', 1)[0]
            below = re.search(r'projects/\$\{?project\}?/\S', code) or re.search(r'projects/\$project/\S', code)
            if below and not read_only.search(code):
                self.fail(f'provision.sh:{number} may write below a project directory: {code.strip()}')

    def test_provision_has_no_recursive_or_following_ownership_change(self):
        for number, line in enumerate(PROVISION.read_text().splitlines(), 1):
            code = line.split('#', 1)[0]
            self.assertIsNone(re.search(r'\b(chown|chmod|install)\b.*(-R\b|--recursive|-L\b|-H\b)', code),
                              f'provision.sh:{number}')
            self.assertIsNone(re.search(r'\binstall -d\b.*\$ROOT/projects/\$project/', code), f'provision.sh:{number}')

    def test_the_controllers_root_script_makes_the_tmp_as_the_account_before_it_binds_it(self):
        receive = remote.RECEIVE
        self.assertIn('/usr/bin/setpriv', receive)
        heal = receive.index("'heal'")
        self.assertLess(heal, receive.index('BindPaths'))
        self.assertLess(receive.index("'mkdirs'"), receive.index('BindPaths'))
        self.assertNotRegex(receive, r'os\.(chown|lchown|chmod|mkdir|makedirs)\(|shutil\.|Path\([^)]*\)\.(mkdir|chmod)')
        # root's only look at the project's tmp is an lstat before the bind
        self.assertIn('tmp.lstat()', receive)


if __name__ == '__main__':
    unittest.main()
