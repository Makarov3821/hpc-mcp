"""Pinned real-Git upgrades with controlled local fetch/pip substitutes, no network."""

from copy import deepcopy
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import venv
from types import SimpleNamespace

from hpc_mcp.installation_guard import InstallationControl, GuardError
from hpc_mcp.upgrade import inspect_plan, prepare, runner_argv
from hpc_mcp.upgrade_backup import manifest
from hpc_mcp.upgrade_execute import Runner
from hpc_mcp import upgrade_support as support
from hpc_mcp.upgrade_support import MARKER, UpgradeError, atomic, digest, fingerprint, private_read

ROOT = Path(__file__).resolve().parents[1]


class UpgradeExecutorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.code = self.root / 'repo'; self.code.mkdir()
        self.env = self.code / '.venv'
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.env)
        self.state = self.root / 'state'; self.state.mkdir()
        self.config = self.root / 'clusters.toml'; self.config.write_text('cluster = "preserve"\n')
        (self.state / 'applications.json').write_text('{"gaussian":1}')
        with closing(sqlite3.connect(self.state / 'history.sqlite3')) as db:
            db.execute('CREATE TABLE runs (id TEXT, data TEXT)')
            db.execute('INSERT INTO runs VALUES (?,?)', ('original', 'preserve history'))
            db.commit()
        (self.code / '.gitignore').write_text('.venv/\n__pycache__/\n*.pyc\n*.egg-info/\n'
                                            '.hpc-mcp-upgrade.json\n.hpc-mcp-environment-*/\n')
        (self.code / 'requirements-mcp.lock').write_text('# fixture dependencies\n')
        package = self.code / 'src/hpc_mcp'; package.mkdir(parents=True)
        metadata = (ROOT / 'src/hpc_mcp/upgrade_metadata.json').read_bytes()
        (package / 'upgrade_metadata.json').write_bytes(metadata)
        (self.code / 'feature.txt').write_text('before\n')
        self.git('init', '--initial-branch=main')
        self.git('remote', 'add', 'origin', 'https://github.com/Makarov3821/hpc-mcp.git')
        self.git('add', '.')
        self.commit('Original version')
        before = self.git('rev-parse', 'HEAD')
        (self.code / 'feature.txt').write_text('after\n')
        self.git('add', '.'); self.commit('Target version')
        target = self.git('rev-parse', 'HEAD')
        self.git('reset', '--hard', before)
        import hashlib
        self.control = InstallationControl(self.code, self.env, self.root / 'control')
        lease = self.control.acquire('cli', self.state, self.config); lease.close()
        self.plan = {'schema_version': 1, 'installation': str(self.code),
            'environment': str(self.env), 'control_dir': str(self.control.root),
            'source_commit': before, 'target_commit': target,
            'target_metadata_sha256': hashlib.sha256(metadata).hexdigest(),
            'origin': 'https://github.com/Makarov3821/hpc-mcp.git', 'branch': 'main',
            'python': fingerprint(self.env / 'bin/python'), 'git': fingerprint(shutil.which('git')),
            'states': [str(self.state)], 'configs': support.config_snapshot([str(self.config)]),
            'tool_profile': 'batch', 'minimum_python': [3, 11], 'full_verification_required': False}
        self.envelope = {'plan': self.plan, 'review_token': digest(self.plan)}
        self.planfile = self.root / 'plan.json'; atomic(self.planfile, self.envelope)
        self.commands = []
        self.fail_install = False
        self.original_command = support.command

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.code), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', message)

    def fake(self, argv, timeout=300, log=None):
        self.commands.append(list(argv))
        if argv[0] == self.plan['python']['path'] and argv[1:4] == ['-I', '-m', 'pip']:
            output = 'fixture==1\n' if argv[4] == 'freeze' else 'No broken requirements found.\n'
            if log:
                Path(log).write_text(output); Path(log).chmod(0o600)
            if argv[4] == 'install':
                (self.env / 'installed-by-fixture').write_text('changed dependencies')
                if self.fail_install:
                    raise UpgradeError('command_failed', 'Synthetic private pip failure.')
            return output
        if 'fetch' in argv:
            # The reviewed target object already exists in this local repository.
            self.assertEqual(argv[-1], self.plan['target_commit'])
            if log:
                Path(log).write_text('Controlled fetch of pinned existing object\n')
                Path(log).chmod(0o600)
            return ''
        return self.original_command(argv, timeout, log)

    def transaction(self):
        return prepare(self.planfile, self.envelope['review_token'], 'Synthetic exact upgrade approval',
                       self.root / 'backup')

    def run_upgrade(self, directory, action='apply'):
        with patch('hpc_mcp.upgrade_support.command', side_effect=self.fake), \
                patch('hpc_mcp.upgrade_execute.command', side_effect=self.fake), \
                patch('hpc_mcp.upgrade_execute.acceptance_verify', side_effect=self.basic_acceptance):
            return Runner(directory).execute(action, timeout=0, reserve=0)

    def basic_acceptance(self, runner, evidence, expected):
        # These tests isolate transaction/recovery mechanics; real acceptance is tested separately.
        from hpc_mcp.upgrade_backup import preservation
        self.assertEqual(self.git('rev-parse', 'HEAD'), expected)
        self.fake([self.plan['python']['path'], '-I', '-m', 'pip', 'check'])
        preservation(self.plan, evidence)

    def test_apply_pins_target_backs_up_all_data_and_waits_for_client_reload(self):
        before = manifest(self.state)
        directory = self.transaction()
        result = self.run_upgrade(directory)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['target_commit'])
        self.assertEqual(self.config.read_text(), 'cluster = "preserve"\n')
        self.assertEqual(manifest(self.state), before)
        self.assertFalse(result['client_reload_verified'])
        self.assertFalse(result['task_state_restored'])
        value = private_read(directory / 'journal.json')
        evidence = private_read(directory / value['backup_evidence'], 64 * 1024 * 1024)
        copied = Path(evidence['states'][0]['backup']) / 'applications.json'
        self.assertNotEqual(copied.stat().st_ino, (self.state / 'applications.json').stat().st_ino)
        self.assertTrue(Path(evidence['states'][0]['consistent_database']).exists())
        self.assertTrue(Path(evidence['source_bundle']).exists())
        self.assertFalse((self.code / MARKER).exists())
        self.assertIsNone(self.control.status()['gate'])
        install = next(a for a in self.commands if a[1:5] == ['-I', '-m', 'pip', 'install'])
        self.assertIn('-c', install)
        self.assertIn(str(self.code / 'requirements-mcp.lock'), install)

    def test_failure_blocks_startup_even_if_temporary_control_store_is_lost_then_resume(self):
        directory = self.transaction(); self.fail_install = True
        result = self.run_upgrade(directory)
        self.assertFalse(result['ok'])
        self.assertTrue((self.code / MARKER).exists())
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['target_commit'])
        shutil.rmtree(self.control.root)
        control = InstallationControl(self.code, self.env, self.control.root)
        with self.assertRaises(GuardError) as error:
            control.acquire('serve', self.state, self.config)
        self.assertEqual(error.exception.code, 'upgrade_recovery_required')
        self.fail_install = False
        result = self.run_upgrade(directory, 'resume')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['target_commit'])

    def test_rollback_restores_code_and_environment_without_restoring_new_history(self):
        directory = self.transaction()
        self.assertTrue(self.run_upgrade(directory)['ok'])
        with closing(sqlite3.connect(self.state / 'history.sqlite3')) as db:
            db.execute('INSERT INTO runs VALUES (?,?)', ('new', 'new event after reconnect'))
            db.commit()
        self.config.write_text('cluster = "new user settings"\n')
        result = self.run_upgrade(directory, 'rollback')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])
        self.assertFalse((self.env / 'installed-by-fixture').exists())
        self.assertTrue(Path(private_read(directory / 'journal.json')['retired_environment']).exists())
        with closing(sqlite3.connect(self.state / 'history.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 2)
        self.assertEqual(self.config.read_text(), 'cluster = "new user settings"\n')
        self.assertFalse(result['task_state_restored'])

    def test_dirty_or_changed_configuration_blocks_before_gate_or_mutation(self):
        directory = self.transaction()
        (self.code / 'feature.txt').write_text('user edit')
        result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'dirty_checkout')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])
        self.assertIsNone(self.control.status()['gate'])
        self.git('checkout', '--', 'feature.txt')
        self.config.write_text('new configuration')
        result = self.run_upgrade(directory, 'resume')
        self.assertEqual(result['error'], 'configuration_changed')
        self.assertFalse((self.code / MARKER).exists())

    def test_main_advancing_after_plan_does_not_change_selected_target(self):
        directory = self.transaction()
        self.git('checkout', '--detach', self.plan['target_commit'])
        (self.code / 'feature.txt').write_text('future main')
        self.git('add', '.'); self.commit('Future main')
        future = self.git('rev-parse', 'HEAD')
        self.git('checkout', 'main')
        self.git('update-ref', 'refs/remotes/origin/main', future)
        result = self.run_upgrade(directory)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['target_commit'])

    def test_backup_failure_keeps_old_code_and_can_be_explicitly_aborted(self):
        directory = self.transaction()
        with patch('hpc_mcp.upgrade_execute.backup', side_effect=OSError('Synthetic full disk')):
            result = self.run_upgrade(directory)
        self.assertFalse(result['ok'])
        self.assertFalse(private_read(directory / 'journal.json')['mutation_started'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])
        result = self.run_upgrade(directory, 'abort')
        self.assertTrue(result['ok'], result)
        self.assertFalse((self.code / MARKER).exists())

    def test_mutated_installation_cannot_be_blindly_aborted(self):
        directory = self.transaction(); self.fail_install = True
        self.assertFalse(self.run_upgrade(directory)['ok'])
        result = self.run_upgrade(directory, 'abort')
        self.assertEqual(result['error'], 'rollback_required')
        self.assertTrue((self.code / MARKER).exists())
        self.fail_install = False
        self.assertTrue(self.run_upgrade(directory, 'resume')['ok'])

    def test_target_metadata_mismatch_stops_before_merge(self):
        self.plan['target_metadata_sha256'] = '0' * 64
        self.envelope['review_token'] = digest(self.plan); atomic(self.planfile, self.envelope)
        directory = self.transaction()
        result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'target_changed')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])
        self.assertFalse(any(a[1:5] == ['-I', '-m', 'pip', 'install'] for a in self.commands))

    def test_tampered_plan_runner_and_backup_are_rejected(self):
        value = deepcopy(self.envelope); value['plan']['target_commit'] = 'f' * 40
        atomic(self.planfile, value)
        with self.assertRaises(UpgradeError):
            inspect_plan(self.planfile)
        atomic(self.planfile, self.envelope)
        directory = self.transaction()
        file = directory / 'runner/hpc_mcp/upgrade_execute.py'
        file.chmod(0o600); file.write_text('tampered')
        with self.assertRaises(UpgradeError) as error:
            Runner(directory)
        self.assertEqual(error.exception.code, 'runner_changed')

    def test_dry_run_does_not_stop_users_create_backup_or_change_checkout(self):
        destination = self.root / 'dry-backup'
        result = subprocess.run([sys.executable, '-m', 'hpc_mcp.upgrade', 'apply', '--plan',
            str(self.planfile), '--backup-dir', str(destination), '--dry-run'],
            capture_output=True, text=True, timeout=20,
            env=dict(os.environ, PYTHONPATH=str(ROOT / 'src')))
        value = json.loads(result.stdout)
        self.assertTrue(value['dry_run'], value)
        self.assertFalse(destination.exists())
        self.assertIsNone(self.control.status()['gate'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])

    def test_backup_destination_cannot_overlap_scope_or_overwrite_existing_backup(self):
        for destination in (self.code / 'backups', self.state / 'backups', self.env / 'backups', self.root):
            with self.subTest(destination=destination), self.assertRaises(UpgradeError):
                inspect_plan(self.planfile, destination)

    def test_immutable_runner_can_report_status_after_installation_modules_are_removed(self):
        directory = self.transaction()
        shutil.rmtree(self.code / 'src')
        result = subprocess.run(runner_argv(directory, 'status'), capture_output=True,
                                text=True, timeout=20)
        value = json.loads(result.stdout)
        self.assertEqual(value['stage'], 'prepared')
        self.assertFalse(value['installation_complete'])

    def test_full_verification_requirement_is_not_silently_skipped(self):
        self.plan['full_verification_required'] = True
        self.envelope['review_token'] = digest(self.plan); atomic(self.planfile, self.envelope)
        directory = self.transaction()
        result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'full_verification_required')
        self.assertIsNone(self.control.status()['gate'])

    def cli_fixture(self):
        """Install local test command providers; executor has no test bypass flags."""
        import sysconfig
        from hpc_mcp.history import History, now
        self.git('checkout', '--detach', self.plan['target_commit'])
        shutil.copytree(ROOT / 'src', self.code / 'src', dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
        shutil.copy2(ROOT / 'pyproject.toml', self.code / 'pyproject.toml')
        self.git('add', '.'); self.commit('Complete local acceptance target')
        self.plan['target_commit'] = self.git('rev-parse', 'HEAD')
        self.git('checkout', 'main')
        with closing(sqlite3.connect(self.state / 'history.sqlite3')) as db:
            db.execute('DROP TABLE runs'); db.commit()
        History(self.state).add({'run_id': 'r_' + 'a' * 32, 'created_at': now(),
                                'phase': 'prepared', 'state': 'unknown'})
        self.config.write_text('[clusters.lab]\nssh_host="unused"\nscheduler="lsf"\nwork_root="/unused"\n')
        self.plan['configs'] = support.config_snapshot([str(self.config)])
        binary = self.root / 'git-local'
        actual_git = shutil.which('git')
        binary.write_text('#!' + sys.executable + '\nimport os,sys\na=sys.argv[1:]\n'
            "if 'fetch' in a:\n i=a.index('origin'); a[i]=" + repr(str(self.code)) + '\n'
            'os.execv(' + repr(actual_git) + ',[' + repr(actual_git) + ']+a)\n')
        binary.chmod(0o700)
        self.plan['git'] = fingerprint(binary)
        library = self.env / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}'
        pip = library / 'site-packages/pip'; pip.mkdir(parents=True)
        (library / 'site-packages/dependencies.pth').write_text(sysconfig.get_path('purelib') + '\n')
        (pip / '__init__.py').write_text('')
        (pip / '__main__.py').write_text("import os,sys,time\nfrom pathlib import Path\n"
            "if sys.argv[1]=='install':\n"
            " Path(sys.prefix,'installed-by-fixture').write_text('installed')\n"
            " if os.environ.get('HPC_TEST_WAIT'): time.sleep(30)\n"
            "print('fixture==1' if sys.argv[1]=='freeze' else 'No broken requirements found.')\n")
        self.envelope['review_token'] = digest(self.plan)
        atomic(self.planfile, self.envelope)

    def test_real_cli_executes_frozen_bundle_with_pinned_local_command_providers(self):
        self.cli_fixture()
        destination = self.root / 'actual-cli-backup'
        result = subprocess.run([sys.executable, '-m', 'hpc_mcp.upgrade', 'apply',
            '--plan', str(self.planfile), '--backup-dir', str(destination),
            '--review-token', self.envelope['review_token'], '--confirmation-note',
            'Synthetic review of fixed local providers', '--wait-seconds', '0'],
            capture_output=True, text=True, timeout=30,
            env=dict(os.environ, PYTHONPATH=str(ROOT / 'src')))
        value = json.loads(result.stdout)
        self.assertTrue(value['ok'], (value, result.stderr))
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['target_commit'])
        self.assertTrue((destination / 'source.bundle').exists() or
                        (destination / 'backup-0/source.bundle').exists())
        self.assertFalse(value['client_reload_verified'])

    def test_crashed_executor_command_is_reaped_before_recovery_can_write(self):
        self.cli_fixture()
        directory = self.transaction()
        process = subprocess.Popen(runner_argv(directory, 'apply', 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=dict(os.environ, HPC_TEST_WAIT='1'))
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                value = private_read(directory / 'journal.json')
                if value['stage'] == 'installing_dependencies' and (self.env / 'installed-by-fixture').exists():
                    break
                if process.poll() is not None:
                    self.fail(str(value))
                time.sleep(0.03)
            self.assertTrue((self.env / 'installed-by-fixture').exists())
            process.kill(); process.wait(timeout=5)
            self.assertTrue((self.code / MARKER).exists())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                import fcntl
                fd = os.open(directory / 'executor.lock', os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.03)
                finally:
                    os.close(fd)
            result = subprocess.run(runner_argv(directory, 'resume', 0), capture_output=True,
                                    text=True, timeout=30)
            value = json.loads(result.stdout)
            self.assertTrue(value['ok'], (value, result.stderr))
        finally:
            if process.poll() is None:
                process.kill(); process.wait(timeout=5)

    def test_plan_saving_binds_real_scope_without_loading_or_rewriting_configuration(self):
        from hpc_mcp.updates import UpdateService
        from hpc_mcp.upgrade_metadata import local_metadata
        guard = {'enforced': True, 'draining': False, 'installation': str(self.code),
                 'environment': str(self.env), 'control_dir': str(self.control.root)}
        runtime = SimpleNamespace(metadata=local_metadata(),
            profile={'configured': None, 'effective': 'batch', 'source': 'default'},
            describe=lambda _: {'reload_required': False, 'installation_control': guard})
        local = {'kind': 'source', 'version': '0.1.0', 'checkout': str(self.code),
                 'commit': self.plan['source_commit'], 'dirty': False, 'branch': 'main',
                 'origin': self.plan['origin'], 'python': self.plan['python']['path']}
        target = {**local_metadata(), 'status': 'verified',
                  'target_commit': self.plan['target_commit'],
                  'sha256': self.plan['target_metadata_sha256']}
        with patch('hpc_mcp.updates.installation', return_value=local), \
                patch('hpc_mcp.updates._request', side_effect=[
                    {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': self.plan['target_commit']}},
                    {'status': 'ahead', 'base_commit': {'sha': self.plan['source_commit']}}]), \
                patch('hpc_mcp.updates.target_metadata', return_value=target):
            result = UpdateService(self.state, runtime, self.config).plan(save_plan=True)
        self.assertTrue(result['execution_plan']['available'], result['execution_plan'])
        saved = private_read(result['execution_plan_path'])
        self.assertEqual(saved['plan']['environment'], str(self.env))
        self.assertEqual(saved['plan']['target_commit'], self.plan['target_commit'])
        self.assertEqual(saved['review_token'], digest(saved['plan']))
        self.assertTrue(result['execution_plan_path'].startswith(str(self.state / 'upgrade-plans')))

    def test_new_state_registration_after_plan_blocks_execution(self):
        directory = self.transaction()
        other = self.root / 'other-state'; other.mkdir()
        lease = self.control.acquire('serve', other, self.config); lease.close()
        result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'scope_changed')
        self.assertFalse((self.code / MARKER).exists())

    def test_wrong_python_environment_and_modified_backups_cannot_be_used(self):
        changed = deepcopy(self.plan)
        changed['environment'] = str(self.root / 'different-env')
        Path(changed['environment']).mkdir()
        (Path(changed['environment']) / 'pyvenv.cfg').write_text('fake')
        with self.assertRaises(UpgradeError) as error:
            support.preflight(changed)
        self.assertEqual(error.exception.code, 'runtime_changed')
        directory = self.transaction(); self.fail_install = True
        self.assertFalse(self.run_upgrade(directory)['ok'])
        value = private_read(directory / 'journal.json')
        with (directory / value['backup_evidence']).open('a') as stream:
            stream.write('tampered')
        result = self.run_upgrade(directory, 'rollback')
        self.assertEqual(result['error'], 'backup_changed')
        self.assertTrue((self.code / MARKER).exists())

    def test_insufficient_space_does_not_merge_or_delete_existing_backups(self):
        directory = self.transaction()
        with patch('hpc_mcp.upgrade_execute.available_space',
                   side_effect=UpgradeError('insufficient_space', 'Synthetic capacity limit')):
            result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'insufficient_space')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.plan['source_commit'])
        self.assertTrue((directory / 'runner').exists())

    def test_tracked_config_or_data_paths_are_rejected_before_modification(self):
        changed = deepcopy(self.plan)
        changed['configs'] = support.config_snapshot([str(self.code / 'feature.txt')])
        with self.assertRaises(UpgradeError) as error:
            support.preflight(changed)
        self.assertEqual(error.exception.code, 'data_tracked_by_git')

    def test_interrupted_environment_pivot_can_resume_rollback(self):
        directory = self.transaction()
        self.assertTrue(self.run_upgrade(directory)['ok'])

        def interrupt(plan, evidence, transaction):
            staging = self.env.parent / ('.hpc-mcp-environment-' + transaction + '-restore')
            retired = self.env.parent / ('.hpc-mcp-environment-' + transaction + '-retired')
            shutil.copytree(evidence['environment'], staging, symlinks=True)
            self.env.rename(retired)
            raise OSError('Synthetic crash between environment renames')

        with patch('hpc_mcp.upgrade_execute.restore_environment', side_effect=interrupt):
            result = self.run_upgrade(directory, 'rollback')
        self.assertFalse(result['ok'])
        self.assertFalse(self.env.exists())
        self.assertTrue((self.code / MARKER).exists())
        self.assertEqual(self.run_upgrade(directory, 'abort')['error'], 'rollback_required')
        result = self.run_upgrade(directory, 'resume')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['outcome'], 'rolled_back')
        self.assertTrue(self.env.exists())
        self.assertFalse((self.env / 'installed-by-fixture').exists())

    def test_concurrent_executor_does_not_rewrite_journal(self):
        import fcntl
        directory = self.transaction()
        before = (directory / 'journal.json').read_bytes()
        with (directory / 'executor.lock').open('w') as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_upgrade(directory)
        self.assertEqual(result['error'], 'executor_active')
        self.assertEqual((directory / 'journal.json').read_bytes(), before)
