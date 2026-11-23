"""userfs: every workspace change refuses a symlink at any component below its base."""
from __future__ import annotations

import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import ROOT, load_module

userfs = load_module('userfs_under_test', ROOT / 'desktop_ci' / 'guest' / 'userfs.py')
SCRIPT = ROOT / 'desktop_ci' / 'guest' / 'userfs.py'


class UserFsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='desktop-userfs-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name) / 'project'
        self.base.mkdir()
        self.victim = Path(temp.name) / 'victim'
        self.victim.mkdir()

    def write(self, rel, data=b'x', *options):
        with patch.object(userfs.sys, 'stdin', io.TextIOWrapper(io.BytesIO(data))):
            userfs.write(str(self.base), rel, '600', *options)

    def test_mkdirs_and_write_create_private_paths(self):
        userfs.mkdirs(str(self.base), 'home', 'profiles/' + 'a' * 64 + '/work')
        self.write('home/.config/mise/config.toml', b'[tools]\n')
        target = self.base / 'home' / '.config' / 'mise' / 'config.toml'
        self.assertEqual(target.read_bytes(), b'[tools]\n')
        self.assertEqual(oct(target.stat().st_mode & 0o777), '0o600')
        self.assertEqual(oct((self.base / 'home').stat().st_mode & 0o777), '0o700')

    def test_a_symlinked_directory_left_by_an_earlier_job_is_never_followed(self):
        (self.base / 'home').mkdir()
        (self.base / 'home' / '.config').symlink_to(self.victim, target_is_directory=True)
        for action in (lambda: self.write('home/.config/mise/config.toml'),
                       lambda: userfs.mkdirs(str(self.base), 'home/.config/mise'),
                       lambda: userfs.symlink(str(self.base), 'home/.config/link', '/etc/passwd')):
            with self.assertRaises(OSError):
                action()
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_a_symlinked_leaf_is_not_written_through_and_remove_unlinks_only_the_link(self):
        secret = self.victim / 'secret'
        secret.write_text('keep')
        (self.base / 'f').symlink_to(secret)
        with self.assertRaises(OSError):
            self.write('f', b'overwritten')
        with self.assertRaises(OSError):
            self.write('f', b'overwritten', True)
        userfs.remove(str(self.base), 'f')
        self.assertFalse((self.base / 'f').is_symlink())
        self.assertEqual(secret.read_text(), 'keep')

    def test_exclusive_write_refuses_an_existing_file(self):
        self.write('f', b'one')
        with self.assertRaises(FileExistsError):
            self.write('f', b'two', True)
        self.assertEqual((self.base / 'f').read_bytes(), b'one')

    def test_absent_symlink_and_remove(self):
        userfs.absent(str(self.base), 'repo/.fixture')
        userfs.mkdirs(str(self.base), 'repo')
        userfs.symlink(str(self.base), 'repo/.fixture', '/some/target')
        with self.assertRaises(FileExistsError):
            userfs.absent(str(self.base), 'repo/.fixture')
        with self.assertRaises(FileExistsError):
            userfs.symlink(str(self.base), 'repo/.fixture', '/other')
        userfs.remove(str(self.base), 'repo/.fixture')
        userfs.remove(str(self.base), 'repo/.fixture')
        userfs.remove(str(self.base), 'missing/dir/file')
        userfs.absent(str(self.base), 'repo/.fixture')

    def test_heal_unlinks_the_first_leftover_symlink_and_nothing_else(self):
        (self.base / 'home').mkdir()
        (self.base / 'home' / '.config').symlink_to(self.victim, target_is_directory=True)
        (self.victim / 'inside').write_text('keep')
        userfs.heal(str(self.base), 'home/.config/mise/config.toml', 'missing/path', 'home')
        self.assertFalse((self.base / 'home' / '.config').is_symlink() or (self.base / 'home' / '.config').exists())
        self.assertEqual((self.victim / 'inside').read_text(), 'keep')
        userfs.mkdirs(str(self.base), 'home/.config/mise')  # now possible
        (self.base / 'plain').write_text('file')
        userfs.heal(str(self.base), 'plain/child')  # a file where a directory belongs is left for the change to refuse
        self.assertEqual((self.base / 'plain').read_text(), 'file')

    def test_paths_must_be_plain_relative_components(self):
        for rel in ('/etc/passwd', '../escape', 'a/../b', 'a//b', '', 'a/ b', 'a/\n', '.', 'a/..'):
            with self.subTest(rel=rel), self.assertRaises(ValueError):
                userfs.mkdirs(str(self.base), rel)

    def test_the_cli_fails_closed_without_leaking_detail(self):
        (self.base / 'd').symlink_to(self.victim, target_is_directory=True)
        done = subprocess.run([sys.executable, '-B', str(SCRIPT), 'mkdirs', str(self.base), 'd/x'],
                              capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stderr.strip(), 'userfs: NotADirectoryError')
        self.assertEqual(list(self.victim.iterdir()), [])
        done = subprocess.run([sys.executable, '-B', '-c', SCRIPT.read_text(), 'write', str(self.base), 'ok', '600'],
                              input=b'data', capture_output=True, timeout=20, check=False)
        self.assertEqual((done.returncode, (self.base / 'ok').read_bytes()), (0, b'data'))


if __name__ == '__main__':
    unittest.main()
