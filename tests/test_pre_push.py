"""The pre-push check reads every commit being pushed: a value that only a middle commit holds, or that is only in a
file name, would still be public for good."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import ROOT

SCRIPT = ROOT / 'scripts' / 'pre_push.py'
# Invented values from documentation ranges; the check gets them from a config written here, never from the real one.
ADDRESS = '2001:db8::77'
CONFIG = f'''host = "ci@desktop-host.example"
runner_id = "00000000-0000-4000-8000-00000000abcd"
guest = "ci-admin@192.0.2.10"
hostname = "planted-guest"
unreachable = [["{ADDRESS}", 22]]
'''


class PrePush(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='desktop-pre-push-')
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        config = self.dir / 'config' / 'desktop-ci'
        config.mkdir(parents=True)
        (config / 'config.toml').write_text(CONFIG)
        (config / 'private-names.txt').write_text('# invented\nZyx Plantedname\n')
        # Nothing inherited: the real config and any DESKTOP_CI_* override stay out of reach.
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.dir / 'home'), 'XDG_CONFIG_HOME': str(config.parent),
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}

    def git(self, repo, *args, email='ci@example.invalid'):
        env = {**self.env, 'GIT_AUTHOR_NAME': 'ci', 'GIT_AUTHOR_EMAIL': email, 'GIT_COMMITTER_NAME': 'ci',
               'GIT_COMMITTER_EMAIL': email}
        return subprocess.run(['git', '-C', str(repo), *args], env=env, capture_output=True, text=True,
                              check=True).stdout.strip()

    def check(self, repo, update):
        return subprocess.run([sys.executable, '-B', str(SCRIPT), 'origin', 'url'], cwd=repo, env=self.env,
                              input=update + '\n', capture_output=True, text=True, timeout=60)

    def push(self, name='notes.md', content='nothing private\n', email='ci@example.invalid', ref='refs/heads/main',
             new_branch=False):
        """The check's verdict on a push of two commits over a public one: the first adds a file, the second removes it
        again. With NEW_BRANCH the remote names no commit of its own, and a tracking ref the clone never pruned still
        covers all three. Returns (result, id of that middle commit)."""
        repo = Path(tempfile.mkdtemp(prefix='repo-', dir=self.dir))
        self.git(repo, 'init', '-q')
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', 'public')
        base = self.git(repo, 'rev-parse', 'HEAD')
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(content)
        self.git(repo, 'add', '--', name)
        self.git(repo, 'commit', '-q', '-m', 'middle', email=email)
        middle = self.git(repo, 'rev-parse', 'HEAD')
        self.git(repo, 'rm', '-q', '--', name)
        self.git(repo, 'commit', '-q', '-m', 'tip')
        tip = self.git(repo, 'rev-parse', 'HEAD')
        if new_branch:
            self.git(repo, 'update-ref', 'refs/remotes/origin/gone', tip)
            base = '0' * 40
        return self.check(repo, f'{ref} {tip} {ref} {base}'), middle[:9]

    def test_a_value_that_only_a_middle_commit_holds_stops_the_push(self):
        clean, _ = self.push()
        self.assertEqual((clean.returncode, clean.stderr), (0, ''))
        lookalike = 'writer@' + 'notusers.noreply.github.com'  # split, so this file itself holds no such address
        for plant, kind, value in (({'content': 'see [2001:0DB8:0:0::0077]:22\n'}, 'a real address', '0DB8'),
                                   ({'email': lookalike}, 'an email address', lookalike)):
            with self.subTest(kind):
                done, middle = self.push(**plant)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertRegex(done.stderr, f'commit {middle}, .*: {kind}')
                self.assertNotIn(value, done.stderr)

    def test_a_value_in_a_file_name_stops_the_push_and_is_not_printed(self):
        done, middle = self.push(name=f'route-{ADDRESS}.md')
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(f'commit {middle}, a file name (withheld): a real address', done.stderr)
        self.assertNotIn(ADDRESS, done.stderr)

    def test_a_stale_tracking_ref_does_not_hide_a_commit(self):
        done, middle = self.push(content=f'{ADDRESS}\n', new_branch=True)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(f'commit {middle}, ', done.stderr)

    def test_a_host_name_inside_a_ref_name_or_a_path_stops_the_push(self):
        for plant, where in (({'ref': 'refs/heads/fix-planted-guest-disk'}, 'the ref name'),
                             ({'name': 'docs/planted-guest-notes.md'}, 'a file name (withheld)')):
            with self.subTest(where):
                done, _ = self.push(**plant)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(f'{where}: a real address or host name', done.stderr)
                self.assertNotIn('planted-guest', done.stderr)

    def test_an_error_inside_the_check_refuses_the_push(self):
        repo = Path(tempfile.mkdtemp(prefix='repo-', dir=self.dir))
        self.git(repo, 'init', '-q')
        done = self.check(repo, f'refs/heads/main {"1" * 40} refs/heads/main {"0" * 40}')  # a commit that is not there
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn('the check failed', done.stderr)


if __name__ == '__main__':
    unittest.main()
