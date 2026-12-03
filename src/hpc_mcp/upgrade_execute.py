"""Immutable-bundle upgrade runner. Never imports target application modules."""

import json
import os
from pathlib import Path
import sys
import time

from .installation_guard import InstallationControl, GuardError, PROTOCOL
from .upgrade_backup import backup, preservation, restore_environment, size, estimate
from .upgrade_metadata import METADATA_PATH, parse_metadata
from .upgrade_acceptance import verify as acceptance_verify
from .upgrade_support import (
    MARKER, RECOVERY_PROTOCOL, UpgradeError, atomic, available_space, command,
    file_hash, git, preflight, private_read, validate_plan,
    config_snapshot, validate_tracked, create_marker, command_window,
)


class Runner:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.path = self.root / 'journal.json'
        self.value = private_read(self.path)
        self.plan = validate_plan(self.value['envelope'])
        self.control = InstallationControl(self.plan['installation'], self.plan['environment'],
                                           self.plan['control_dir'])
        self.check_bundle()

    def check_bundle(self):
        for name, expected in self.value['bundle_files'].items():
            path = self.root / 'runner' / 'hpc_mcp' / name
            if path.is_symlink() or file_hash(path) != expected:
                raise UpgradeError('runner_changed', 'Immutable runner files changed; preserve recovery evidence.')

    def stage(self, name, **fields):
        self.value.update(stage=name, updated_at=time.time(), **fields)
        self.value.setdefault('events', []).append({'stage': name, 'at': time.time()})
        atomic(self.path, self.value)

    def run(self, argv, name, timeout=300):
        log = self.root / f'{len(self.value.get("events", [])):03d}-{name}.log'
        self.stage(name, last_log=str(log))
        return command(argv, timeout=timeout, log=log)

    def evidence(self):
        path = self.root / self.value['backup_evidence']
        if file_hash(path) != self.value['backup_evidence_sha256']:
            raise UpgradeError('backup_changed', 'Backup evidence changed; automatic recovery is blocked.')
        return private_read(path, 64 * 1024 * 1024)

    def marker_roots(self):
        return sorted(set([self.plan['installation'], self.plan['environment'],
                           *(p for p in self.plan['states'] if Path(p).exists())]))

    def markers(self, create=False):
        value = {'protocol': RECOVERY_PROTOCOL, 'transaction': self.value['transaction'],
                 'journal': str(self.path), 'review_token': self.value['envelope']['review_token']}
        for root in self.marker_roots():
            path = Path(root) / MARKER
            if path.exists() or path.is_symlink():
                if private_read(path) != value:
                    raise UpgradeError('recovery_marker_conflict', 'A different recovery marker occupies this scope.')
            elif create and Path(root).is_dir():
                create_marker(path, value)
            elif self.value.get('mutation_started') and not self.value.get('verified') \
                    and not (root == self.plan['environment']
                             and self.value.get('environment_restore_started')
                             and not Path(root).exists()):
                raise UpgradeError('recovery_marker_missing', 'A durable recovery marker disappeared; inspect before recovery.')

    def clear_markers(self):
        self.markers()
        for root in self.marker_roots():
            (Path(root) / MARKER).unlink(missing_ok=True)
            if Path(root).is_dir():
                fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    def bound_scope(self):
        scope = self.control._catalog()
        if not set(scope['states']) <= set(self.plan['states']) \
                or not set(scope['configs']) <= {c['path'] for c in self.plan['configs']} \
                or not set(scope['environments']) <= {self.plan['environment']}:
            raise UpgradeError('scope_changed', 'Installation inventory expanded after planning; create a new plan.')

    def drain(self, timeout):
        token = self.value.get('gate_token')
        if token is None or self.control.status()['gate'] is None:
            started = self.control.begin('Approved standalone upgrade', self.plan['states'])
            token = started['token']
            self.stage('draining', gate_token=token)
        deadline = time.monotonic() + timeout
        while True:
            status = self.control.status()
            if status['ready_for_exclusive']:
                return token
            if time.monotonic() >= deadline:
                self.stage('waiting_for_clients', blockers=status['blockers'])
                raise UpgradeError('drain_timeout', 'Close related MCP clients and finish or inspect operations, then resume.')
            time.sleep(0.2)

    def verify_target(self):
        target = self.plan['target_commit']
        git(self.plan, 'merge-base', '--is-ancestor', self.plan['source_commit'], target)
        # git() strips trailing newlines; recover exact blob bytes through a bounded command.
        from .upgrade_support import command as read_command
        data = read_command([self.plan['git']['path'], '-C', self.plan['installation'],
                             'show', target + ':' + METADATA_PATH]).encode()
        import hashlib
        if hashlib.sha256(data).hexdigest() != self.plan['target_metadata_sha256']:
            raise UpgradeError('target_changed', 'Fetched metadata does not match the reviewed target.')
        metadata = parse_metadata(data)
        validate_tracked(self.plan, git(self.plan, 'ls-tree', '-rz', '--name-only', target).split('\0'))
        if metadata['installation_control_protocol'] != PROTOCOL \
                or metadata['upgrade_recovery_protocol'] != RECOVERY_PROTOCOL:
            raise UpgradeError('target_protocol_unknown', 'Target startup/recovery protocol is incompatible.')
        if metadata['manual_migration_required'] or tuple(metadata['minimum_python']) > sys.version_info[:2]:
            raise UpgradeError('target_incompatible', 'Target needs a different runtime or a manual migration.')
        if self.plan['tool_profile'] not in metadata['supported_tool_profiles']:
            raise UpgradeError('target_incompatible', 'Target does not support the reviewed tool profile.')
        if (metadata['full_verification_required'] or
                'full' in metadata.get('required_upgrade_checks', [])) \
                and self.plan.get('verification', 'quick') != 'full':
            raise UpgradeError('full_verification_required', 'Fetched target requires an explicit full plan.')
        self.stage('target_verified')

    def verify(self, evidence, expected):
        acceptance_verify(self, evidence, expected)
        self.stage('verified', verified=True)

    def execute(self, action='apply', timeout=None, reserve=None):
        budgets = self.plan.get('budgets', {})
        timeout = budgets.get('wait_seconds', 300) if timeout is None else timeout
        reserve = budgets.get('reserve_bytes', 64 * 1024**2) if reserve is None else reserve
        import fcntl
        from .installation_guard import _open, _lock
        lock = _open(self.root / 'executor.lock')
        try:
            _lock(lock, fcntl.LOCK_EX)
        except GuardError:
            os.close(lock)
            return {'ok': False, 'error': 'executor_active',
                    'message': 'Another executor owns this transaction; use status.'}
        try:
            self.value = private_read(self.path)
            if action == 'resume':
                action = self.value.get('operation', 'apply')
            if self.value.get('complete') and action != 'rollback':
                raise UpgradeError('transaction_complete', 'This transaction is already complete.')
            if action == 'abort' and self.value.get('mutation_started'):
                raise UpgradeError('rollback_required', 'Installation changed; use rollback or resume instead of abort.')
            if self.plan['full_verification_required'] and action == 'apply' \
                    and self.plan.get('verification', 'quick') != 'full':
                raise UpgradeError('full_verification_required', 'Target requires an explicit full verification plan.')
            if action == 'rollback' and self.value.get('complete'):
                if self.value.get('outcome') != 'installed':
                    raise UpgradeError('transaction_complete', 'Only an installed transaction can be rolled back.')
                self.stage('rollback_requested', complete=False, active=True, gate_token=None,
                           mutation_started=False, verified=False, outcome=None)
            self.stage('preflight', operation=action, error_code=None, message=None)
            self.bound_scope()
            allowed = ([self.plan['source_commit']] if action == 'abort'
                       else [self.plan['source_commit'], self.plan['target_commit']])
            preflight(self.plan, allowed_heads=allowed, check_python=action != 'rollback',
                      check_configs=action != 'rollback')
            self.markers(create=action != 'abort' and bool(self.value.get('gate_token')))
            gate = self.control.status()['gate']
            if gate and gate['phase'] != 'draining':
                self.control.resolve(self.value['gate_token'], 'recover', 'Inspected transaction; retry fixed operation')
            token = self.drain(timeout)
            with self.control.exclusive(token) as window, command_window(
                (*window['exclusive_fds'], lock)):
                self.bound_scope()
                self.markers(create=action != 'abort')
                preflight(self.plan, allowed_heads=allowed, check_python=action != 'rollback',
                          check_configs=action != 'rollback')
                if action == 'abort':
                    if self.value.get('mutation_started'):
                        raise UpgradeError('rollback_required', 'Installation changed; use rollback or resume instead of abort.')
                    self.stage('aborted', verified=True)
                elif action == 'rollback':
                    evidence = self.evidence()
                    latest = dict(self.plan, configs=config_snapshot(c['path'] for c in self.plan['configs']))
                    available_space(self.root, sum(size(p) for p in self.plan['states']) * 2, reserve)
                    attempt = len(list(self.root.glob('rollback-state-*')))
                    current = backup(latest, self.root / f'rollback-state-{attempt}', include_environment=False)
                    self.stage('rollback_data_backed_up')
                    self.stage('restoring_environment', environment_restore_started=True,
                               mutation_started=True)
                    available_space(Path(self.plan['environment']).parent,
                                    size(evidence['environment']), reserve)
                    restored = restore_environment(self.plan, evidence, self.value['transaction'])
                    self.stage('environment_restored', retired_environment=restored['retired'])
                    preflight(self.plan, allowed_heads=allowed, check_python=False, check_configs=False)
                    if file_hash(self.plan['python']['path']) != self.plan['python']['sha256']:
                        raise UpgradeError('restore_failed', 'Restored Python executable differs from the backup binding.')
                    git(self.plan, 'reset', '--hard', self.plan['source_commit'],
                        log=self.root / f'rollback-{len(self.value["events"])}.log')
                    self.verify(current, self.plan['source_commit'])
                    self.value['outcome'] = 'rolled_back'
                else:
                    if 'backup_evidence' not in self.value:
                        available_space(self.root, estimate(self.plan), reserve)
                        self.run([self.plan['python']['path'], '-I', '-m', 'pip', 'check'], 'baseline_dependency_check')
                        freeze = self.run([self.plan['python']['path'], '-I', '-m', 'pip', 'freeze', '--all'], 'dependency_inventory')
                        del freeze
                        attempt = len(list(self.root.glob('backup-*')))
                        self.stage('backing_up')
                        evidence = backup(self.plan, self.root / f'backup-{attempt}')
                        atomic(self.root / 'backup-evidence.json', evidence)
                        self.stage('backup_complete', backup_evidence='backup-evidence.json',
                                   backup_evidence_sha256=file_hash(self.root / 'backup-evidence.json'))
                    evidence = self.evidence()
                    preservation(self.plan, evidence)
                    self.stage('fetching')
                    git(self.plan, 'fetch', '--no-tags', 'origin', self.plan['target_commit'],
                        log=self.root / f'fetch-{len(self.value["events"])}.log')
                    self.verify_target()
                    self.stage('merging', mutation_started=True)
                    if git(self.plan, 'rev-parse', 'HEAD') != self.plan['target_commit']:
                        git(self.plan, 'merge', '--ff-only', '--no-edit', self.plan['target_commit'],
                            log=self.root / f'merge-{len(self.value["events"])}.log')
                    self.stage('code_updated')
                    preflight(self.plan, allowed_heads=[self.plan['target_commit']])
                    self.run([self.plan['python']['path'], '-I', '-m', 'pip', 'install', '--upgrade', '-c',
                        str(Path(self.plan['installation']) / 'requirements-mcp.lock'), '-e',
                        self.plan['installation'] + '[mcp]'], 'installing_dependencies', timeout=budgets.get('install_seconds', 900))
                    self.stage('dependencies_installed')
                    self.verify(evidence, self.plan['target_commit'])
                    self.value['outcome'] = 'installed'
                self.clear_markers()
            self.control.resolve(token, 'reopen', 'Fixed source, dependencies and preserved data verified')
            self.stage('complete', complete=True, active=False, gate_token=None,
                       client_reload_verified=False, installation_complete=action != 'abort',
                       task_state_restored=False, error_code=None, message=None)
            return self.summary()
        except (UpgradeError, GuardError, OSError, ValueError) as error:
            if self.value.get('complete'):
                return {'ok': False, 'error': getattr(error, 'code', 'upgrade_failed'),
                        'message': str(error)}
            self.stage('failed', error_code=getattr(error, 'code', 'upgrade_failed'),
                       message=str(error) if isinstance(error, (UpgradeError, GuardError))
                       else 'Upgrade failed; inspect the private stage log and recovery evidence.')
            return self.summary()
        finally:
            os.close(lock)

    def summary(self):
        return {'ok': bool(self.value.get('complete')), 'transaction': self.value['transaction'],
                'stage': self.value['stage'], 'outcome': self.value.get('outcome'),
                'source_commit': self.plan['source_commit'], 'target_commit': self.plan['target_commit'],
                'journal': str(self.path), 'backup_dir': str(self.root),
                'error': self.value.get('error_code'), 'message': self.value.get('message'),
                'installation_complete': self.value.get('installation_complete', False),
                'client_reload_verified': False, 'task_state_restored': False,
                'verification_report': self.value.get('verification_report'),
                'verification_status': self.value.get('verification_status'),
                'verification': self.plan.get('verification', 'quick'),
                'restart': {'python': self.plan['python']['path'], 'configs': self.plan['configs'],
                            'states': self.plan['states'], 'tool_profile': self.plan['tool_profile']},
                'next_step': 'Reconnect the MCP client and verify server_version startup SHA.'
                    if self.value.get('complete') else 'Inspect status and logs; resume, rollback or abort explicitly.'}


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['apply', 'resume', 'rollback', 'abort', 'status'])
    parser.add_argument('--transaction', required=True)
    parser.add_argument('--wait-seconds', type=int)
    args = parser.parse_args()
    try:
        if args.wait_seconds is not None and not 0 <= args.wait_seconds <= 86400:
            raise UpgradeError('invalid_wait', 'wait-seconds must be between 0 and 86400.')
        runner = Runner(args.transaction)
        result = runner.summary() if args.action == 'status' else runner.execute(
            args.action, timeout=args.wait_seconds)
    except (UpgradeError, GuardError, OSError, ValueError, KeyError, TypeError):
        result = {'ok': False, 'error': 'recovery_unavailable',
                  'message': 'Cannot read the frozen recovery state; preserve the transaction and inspect it.'}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['ok'] else 1
