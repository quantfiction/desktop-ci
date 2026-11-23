"""Guest isolation: root never touches CI-writable paths, projects never share an identity,
and public-network steps run without fixtures and with the guest's services out of reach."""
from __future__ import annotations

import inspect
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.helpers import as_current_user, load_worker, sample_config


class Workspace(unittest.TestCase):
    def setUp(self):
        self.worker = load_worker()
        temp = tempfile.TemporaryDirectory(prefix='desktop-isolation-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.worker.GATE_HOME = self.root / 'gate'
        self.worker.configure_workspace('demo', 'a' * 64)
        self.worker.PROJECT_HOME.mkdir(parents=True, mode=0o700)
        self.victim = self.root / 'victim'
        self.victim.mkdir()
        self.config = sample_config(fixture={'env_file': '.env'})
        self.base = {'APP_ENV': 'test', 'POSTGRES_PASSWORD': 's3cret'}

    def prepare(self):
        with as_current_user(self.worker):
            self.worker.reset_workspace()


class RootNeverFollowsCiPaths(Workspace):
    """P1: $HOME/.config and its parents are writable by the project account, so a job can
    leave a symlink there; root must not write, chown or create through it."""

    def test_a_symlink_left_by_an_earlier_job_cannot_redirect_the_pin_write(self):
        (self.worker.HOME).mkdir(parents=True)
        (self.worker.HOME / '.config').symlink_to(self.victim, target_is_directory=True)
        with as_current_user(self.worker):
            self.worker.write_pins({'node': '24.19.0'})
        self.assertEqual(list(self.victim.rglob('*')), [])  # nothing landed in the link's target
        config = self.worker.HOME / '.config'
        self.assertFalse(config.is_symlink())  # the leftover link was unlinked, so later jobs still run
        self.assertTrue((config / 'mise' / 'config.toml').is_file())

    def test_a_symlinked_leaf_cannot_redirect_the_pin_write_either(self):
        config_dir = self.worker.HOME / '.config' / 'mise'
        config_dir.mkdir(parents=True)
        target = self.victim / 'precious'
        target.write_text('keep')
        (config_dir / 'config.toml').symlink_to(target)
        with as_current_user(self.worker):
            self.worker.write_pins({'node': '24.19.0'})
        self.assertEqual(target.read_text(), 'keep')
        self.assertFalse((config_dir / 'config.toml').is_symlink())

    def test_a_symlink_in_the_workspace_cannot_redirect_reset(self):
        (self.worker.PROJECT_HOME / 'profiles').symlink_to(self.victim, target_is_directory=True)
        self.prepare()
        self.assertEqual(list(self.victim.iterdir()), [])
        self.assertFalse((self.worker.PROJECT_HOME / 'profiles').is_symlink())
        self.assertTrue(self.worker.WORK.is_dir())

    def test_a_file_where_a_directory_belongs_is_cleared_as_part_of_the_wipe(self):
        (self.worker.PROJECT_HOME / 'profiles').write_text('not a directory')
        (self.worker.PROJECT_HOME / 'home').write_text('nor is this')
        self.prepare()
        self.assertTrue(self.worker.HOME.is_dir() and self.worker.WORK.is_dir())

    def test_pins_are_written_by_the_project_user_and_replaced_each_job(self):
        with as_current_user(self.worker):
            self.worker.write_pins({'node': '24.19.0'})
            self.worker.write_pins({'node': '24.20.0', 'pnpm': '10.33.4'})
        text = (self.worker.HOME / '.config' / 'mise' / 'config.toml').read_text()
        self.assertEqual(text, '[tools]\n"node" = "24.20.0"\n"pnpm" = "10.33.4"\n')

    def test_the_worker_has_no_privileged_write_beneath_a_project_directory(self):
        """Static guard: any line touching a project path with a write-ish call is a regression."""
        source = inspect.getsource(self.worker)
        self.assertIsNone(re.search(r'os\.chown|os\.lchown|shutil\.', source), 'root must not chown or shutil')
        names = re.compile(r'\b(PROJECT_HOME|HOME|WORK|REPO|JOB_CACHE|PROFILE_HOME|bundle)\b')
        writes = re.compile(r'\.mkdir\(|\.write_text\(|\.write_bytes\(|\.symlink_to\(|\.unlink\(|os\.chmod|os\.makedirs|'
                            r'os\.open\(|\bopen\(')
        offenders = [line.strip() for line in source.splitlines()
                     if not line.lstrip().startswith('#') and names.search(line) and writes.search(line)]
        self.assertEqual(offenders, [])

    def test_the_job_reaps_the_project_accounts_processes_before_it_reports(self):
        """A red job's orphans (seen: `sleep`s from a failed test setup) kept the unit open until
        systemd killed it, so the receipt arrived with a failing transport status."""
        main = inspect.getsource(self.worker.main)
        self.assertLess(main.index('reap_user_processes()'), main.index('build_result('))
        with patch.object(self.worker, 'as_user') as run:
            self.worker.reap_user_processes()
        self.assertEqual(run.call_args.args[0], ['/usr/bin/kill', '-KILL', '-1'])

    def test_the_roots_above_the_project_must_be_root_owned_and_the_project_private(self):
        worker = load_worker()
        worker.GATE_HOME = self.root / 'layout'
        worker.configure_workspace('demo', 'a' * 64)
        (worker.GATE_HOME / 'projects').mkdir(parents=True)
        for path in (worker.GATE_HOME, worker.GATE_HOME / 'projects'):
            path.chmod(0o755)
        account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
        with patch.object(worker, 'account', return_value=account):
            if os.getuid() != 0:
                with self.assertRaisesRegex(AssertionError, 'not root-owned'):
                    worker.verify_project_roots()  # the test's own user stands in for "not root"
            real = os.lstat

            def as_root(path, *args, **kwargs):
                info = real(path, *args, **kwargs)
                fields = list(info)
                if Path(path) in (worker.GATE_HOME, worker.GATE_HOME / 'projects'):
                    fields[4] = 0
                return os.stat_result(fields)

            worker.PROJECT_HOME.mkdir(mode=0o750)
            with patch.object(worker.os, 'lstat', as_root):
                with self.assertRaisesRegex(AssertionError, 'not provisioned'):
                    worker.verify_project_roots()  # group-readable
                worker.PROJECT_HOME.chmod(0o700)
                worker.verify_project_roots()
                (worker.GATE_HOME / 'projects').chmod(0o775)
                with self.assertRaisesRegex(AssertionError, 'not root-owned'):
                    worker.verify_project_roots()  # a group-writable parent


class NothingSurvivesToTheNextJob(Workspace):
    """Whatever a fixture-bearing step wrote anywhere the account can write is gone before the next job's
    first (networked) step runs: the next job gets a fresh HOME, tmp, workspace and cache."""

    def prepare_sweeping(self, scratch, account):
        with as_current_user(self.worker), patch.object(self.worker, 'SHARED_SCRATCH', (scratch,)), \
                patch.object(self.worker.pwd, 'getpwall', return_value=[account]):
            self.worker.reset_workspace()

    def plant(self, scratch):
        w = self.worker
        spots = {'home': w.HOME / '.cache' / 'copy', 'dotfile': w.HOME / '.npmrc', 'mise': w.HOME / '.local/share/mise/installs/node/x',
                 'workspace': w.REPO / 'copy', 'tmp': w.PROJECT_HOME / 'tmp' / 'deep' / 'copy',
                 'turbo': w.JOB_CACHE / 'entry', 'scratch': scratch / 'copy'}
        for spot in spots.values():
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text('POSTGRES_PASSWORD=s3cret\n')
        locked = w.HOME / 'locked'
        locked.mkdir()
        (locked / 'copy').write_text('s3cret')
        locked.chmod(0o000)  # a job can make its own directories unreadable
        return spots

    def test_a_fixture_copy_from_job_n_is_not_readable_in_job_n_plus_1(self):
        scratch = self.root / 'shared-scratch'
        scratch.mkdir()
        self.prepare()
        spots = self.plant(scratch)
        me = SimpleNamespace(pw_name='ci-demo', pw_uid=os.getuid(), pw_gid=os.getgid())
        self.prepare_sweeping(scratch, me)
        for label, spot in spots.items():
            with self.subTest(copy=label):
                self.assertFalse(spot.exists() or spot.is_symlink(), f'{label} survived into the next job')
        self.assertEqual([p.name for p in (self.worker.HOME).rglob('*') if p.is_file()], [])
        self.assertTrue(self.worker.WORK.is_dir() and self.worker.JOB_CACHE.is_dir())

    def test_anything_else_in_the_project_directory_goes_too(self):
        """Found on the guest: a job moved `tmp` aside (`tmp.moved`) and it survived the wipe."""
        self.prepare()
        for name in ('tmp.moved', 'stash', '.hidden'):
            (self.worker.PROJECT_HOME / name).mkdir()
            (self.worker.PROJECT_HOME / name / 'copy').write_text('s3cret')
        (self.worker.PROJECT_HOME / 'loose-file').write_text('s3cret')
        self.prepare()
        self.assertEqual(sorted(p.name for p in self.worker.PROJECT_HOME.iterdir()), ['home', 'profiles', 'tmp'])

    def test_only_the_project_accounts_files_are_swept_from_shared_scratch(self):
        scratch = self.root / 'shared-scratch'
        scratch.mkdir()
        (scratch / 'other-users-file').write_text('not ours')
        me = SimpleNamespace(pw_name='ci-demo', pw_uid=os.getuid() + 1, pw_gid=0)  # the "account" is someone else
        self.prepare_sweeping(scratch, me)
        self.assertEqual((scratch / 'other-users-file').read_text(), 'not ours')

    def test_a_symlink_in_shared_scratch_is_unlinked_not_followed(self):
        scratch = self.root / 'shared-scratch'
        scratch.mkdir()
        precious = self.victim / 'precious'
        precious.write_text('keep')
        (scratch / 'link').symlink_to(precious)
        me = SimpleNamespace(pw_name='ci-demo', pw_uid=os.getuid(), pw_gid=os.getgid())
        self.prepare_sweeping(scratch, me)
        self.assertEqual(precious.read_text(), 'keep')
        self.assertFalse((scratch / 'link').is_symlink())

    def test_no_cache_outlives_a_job(self):
        self.assertFalse(hasattr(self.worker, 'SHARED_CACHE'))
        main = inspect.getsource(self.worker.main)
        self.assertNotIn('--update=none', main)


class FixtureStaging(Workspace):
    def stage(self, present):
        with as_current_user(self.worker):
            self.worker.stage_fixture(present, self.config, self.base)

    def test_the_fixture_file_and_link_come_and_go(self):
        self.prepare()
        self.worker.REPO.mkdir()
        fixture = self.worker.WORK / 'ci-fixture.env'
        link = self.worker.REPO / '.env'
        self.stage(True)
        self.assertEqual(fixture.read_text(), 'APP_ENV=test\nPOSTGRES_PASSWORD=s3cret\n')
        self.assertEqual((os.readlink(link), oct(fixture.stat().st_mode & 0o777)), (str(fixture), '0o600'))
        self.stage(False)
        self.assertFalse(fixture.exists() or link.is_symlink() or link.exists())
        self.stage(True)  # idempotent in both directions
        self.stage(True)
        self.assertTrue(fixture.exists())

    def test_a_planted_symlink_is_removed_not_followed(self):
        self.prepare()
        self.worker.REPO.mkdir()
        precious = self.victim / 'precious'
        precious.write_text('keep')
        (self.worker.WORK / 'ci-fixture.env').symlink_to(precious)
        (self.worker.REPO / '.env').write_text('planted by a networked step')
        self.stage(True)
        self.assertEqual(precious.read_text(), 'keep')
        self.assertEqual((self.worker.WORK / 'ci-fixture.env').read_text(),
                         'APP_ENV=test\nPOSTGRES_PASSWORD=s3cret\n')
        self.assertTrue((self.worker.REPO / '.env').is_symlink())


class SetupStepsRunWithoutFixtures(Workspace):
    def drive(self, setup):
        config = {**self.config, 'setup': setup}
        events = []

        class FakeJob:
            def require(_, name, argv, env, cwd, **options):
                events.append(('step', name, bool(options.get('public')), 'POSTGRES_PASSWORD' in env))

        with patch.object(self.worker, 'stage_fixture',
                          side_effect=lambda present, *_: events.append(('fixture', present))), \
                patch.object(self.worker, 'reap_user_processes', side_effect=lambda: events.append(('reap',))):
            self.worker.run_setup_steps(FakeJob(), config, self.base)
        return events

    def step(self, name, network):
        return {'name': name, 'task': None, 'argv': ['x'], 'args': [], 'network': network, 'timeout': 60}

    def test_every_networked_step_runs_first_without_the_fixture_then_the_fixture_goes_in_once(self):
        events = self.drive([self.step('install', True), self.step('more', True), self.step('patch', False),
                             self.step('build', False)])
        self.assertEqual(events, [
            ('fixture', False), ('step', 'install', True, False), ('reap',),
            ('step', 'more', True, False), ('reap',),
            ('fixture', True), ('step', 'patch', False, True), ('step', 'build', False, True)])

    def test_a_networked_step_after_a_fixture_step_is_refused_even_if_validation_was_bypassed(self):
        with self.assertRaisesRegex(AssertionError, 'network step after'):
            self.drive([self.step('patch', False), self.step('late', True)])

    def test_local_steps_still_see_the_fixture_and_it_is_in_place_afterwards(self):
        self.assertEqual(self.drive([self.step('patch', False)]),
                         [('fixture', True), ('step', 'patch', False, True)])
        self.assertEqual(self.drive([]), [('fixture', True)])


class NetworkBlock(Workspace):
    def test_the_ruleset_rejects_loopback_and_private_ranges_but_not_dns_or_the_public_net(self):
        rules = self.worker.firewall_ruleset(1234)
        self.assertIn('meta skuid 1234 oifname "lo" reject', rules)
        for fragment in ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16',
                         '100.64.0.0/10', '::1', 'fc00::/7', 'fe80::/10'):
            self.assertIn(fragment, rules)
        self.assertLess(rules.index('127.0.0.53 udp dport 53 accept'), rules.index('oifname "lo" reject'))
        self.assertIn('policy accept', rules)  # public egress stays open
        self.assertEqual(rules.count('meta skuid'), rules.count('meta skuid 1234'))  # only this account

    def install(self, nft_returns=0, listing_has_rule=True, probe_exit=0):
        worker = self.worker
        rule = 'meta skuid 1234 oifname "lo" reject' if listing_has_rule else ''
        outcomes = [subprocess.CompletedProcess([], nft_returns, '', 'boom'),
                    subprocess.CompletedProcess([], 0, rule, '')]
        with patch.object(worker.subprocess, 'run', side_effect=outcomes), \
                patch.object(worker, 'as_user', return_value=subprocess.CompletedProcess([], probe_exit)):
            worker.install_loopback_block(1234)

    def test_it_is_installed_and_proven_before_a_public_step_may_run(self):
        self.install()
        self.assertEqual(self.worker.NETWORK_BLOCK, 1234)

    def test_any_doubt_fails_closed_and_leaves_no_block_recorded(self):
        for label, options, message in (('nft failed', {'nft_returns': 1}, 'could not install'),
                                        ('rule not listed', {'listing_has_rule': False}, 'not in place'),
                                        ('probe connected', {'probe_exit': 7}, 'does not stop loopback'),
                                        ('probe errored', {'probe_exit': 1}, 'does not stop loopback')):
            with self.subTest(case=label):
                self.worker.NETWORK_BLOCK = 99
                with self.assertRaisesRegex(AssertionError, message):
                    self.install(**options)
                self.assertIsNone(self.worker.NETWORK_BLOCK)

    def test_a_public_step_refuses_to_run_without_the_block(self):
        job = self.worker.Job(self.root, {'steps': [], 'started': 0}, ['toolchain-install'], 600)
        account = SimpleNamespace(pw_uid=1234, pw_gid=1234)
        with patch.object(self.worker, 'account', return_value=account), \
                patch.object(self.worker, 'drop_privileges', lambda network: []):
            self.worker.NETWORK_BLOCK = None
            with self.assertRaisesRegex(AssertionError, 'without the loopback block'):
                job.step('toolchain-install', ['/bin/true'], {}, '/', public=True)
            self.assertEqual(job.state['steps'], [])
            self.worker.NETWORK_BLOCK = 4321  # a block for some other account does not count
            with self.assertRaises(AssertionError):
                job.step('toolchain-install', ['/bin/true'], {}, '/', public=True)
            self.worker.NETWORK_BLOCK = 1234
            code, _ = job.step('toolchain-install', ['/bin/true'], {}, '/', public=True)
            self.assertEqual(code, 0)


class ProjectIdentity(Workspace):
    def test_each_project_has_its_own_account_and_directories(self):
        worker = self.worker
        seen = {}
        for name in ('mindhive', 'argus'):
            worker.configure_workspace(name, 'a' * 64)
            seen[name] = (worker.ACCOUNT_NAME, worker.PROJECT_HOME, worker.CLEAN['USER'], worker.CLEAN['HOME'])
        self.assertEqual(seen['mindhive'][0], 'ci-mindhive')
        self.assertEqual(seen['argus'][0], 'ci-argus')
        self.assertNotEqual(seen['mindhive'][1], seen['argus'][1])
        self.assertTrue(seen['argus'][3].startswith(str(seen['argus'][1])))

    def test_an_account_must_be_unprivileged_and_have_no_extra_groups(self):
        worker = self.worker
        for label, info, groups in (('root', SimpleNamespace(pw_uid=0, pw_gid=1000), [1000]),
                                    ('root group', SimpleNamespace(pw_uid=1000, pw_gid=0), [0]),
                                    ('docker group', SimpleNamespace(pw_uid=1000, pw_gid=1000), [1000, 112])):
            with self.subTest(case=label), patch.object(worker.pwd, 'getpwnam', return_value=info), \
                    patch.object(worker.os, 'getgrouplist', return_value=groups), \
                    self.assertRaises(AssertionError):
                worker.account()
        info = SimpleNamespace(pw_uid=1000, pw_gid=1000)
        with patch.object(worker.pwd, 'getpwnam', return_value=info) as lookup, \
                patch.object(worker.os, 'getgrouplist', return_value=[1000]):
            self.assertEqual(worker.account(), info)
            lookup.assert_called_with('ci-demo')

    def request(self, **changes):
        return {'project': 'demo', 'operation': 'checks', 'required': None, 'required_sha256': None, **changes}

    def test_a_config_naming_another_project_is_refused(self):
        self.worker.check_request_binding(self.request(), self.config)
        with self.assertRaisesRegex(AssertionError, 'project mismatch'):
            self.worker.check_request_binding(self.request(project='mindhive'), self.config)
        with self.assertRaises(AssertionError):
            self.worker.check_request_binding(self.request(project=None), self.config)

    def test_a_required_profile_must_be_valid_hashed_and_match_the_phases(self):
        required = {'version': 1, 'phases': ['lint', 'typecheck', 'test'], 'census': 'preflight-history',
                    'min_tests_passed': 1, 'critical_suite_pattern': None, 'required_reports': {}}
        digest = 'a' * 64
        self.worker.check_request_binding(self.request(required=required, required_sha256=digest), self.config)
        for label, changes in (('no hash', {'required': required}), ('hash only', {'required_sha256': digest}),
                               ('bad hash', {'required': required, 'required_sha256': 'x'}),
                               ('not normalized', {'required': {**required, 'extra': 1}, 'required_sha256': digest}),
                               ('other phases', {'required': {**required, 'phases': ['lint']},
                                                 'required_sha256': digest})):
            with self.subTest(case=label), self.assertRaises(Exception):
                self.worker.check_request_binding(self.request(**changes), self.config)
        # A bisect carries no profile and runs whatever phases the config has.
        self.worker.check_request_binding(self.request(operation='bisect'), self.config)

    def test_fixtures_are_root_owned_not_the_project_accounts(self):
        worker = self.worker
        worker.FIXTURE_ROOT = self.root / 'fixtures'
        worker.FIXTURE_ROOT.mkdir()
        path = worker.FIXTURE_ROOT / 'demo.env'
        self.assertEqual(worker.guest_fixture('demo'), {})
        path.write_text('POSTGRES_PASSWORD=pw\n')
        path.chmod(0o600)
        if os.getuid() != 0:
            with self.assertRaises(AssertionError):
                worker.guest_fixture('demo')  # owned by a non-root user
        path.chmod(0o644)
        with self.assertRaises(AssertionError):
            worker.guest_fixture('demo')
        path.unlink()
        path.symlink_to(self.victim)
        with self.assertRaises(AssertionError):
            worker.guest_fixture('demo')


if __name__ == '__main__':
    unittest.main()
