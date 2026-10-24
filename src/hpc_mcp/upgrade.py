"""Prepare an immutable stdlib runner outside the installation, then hand off to it."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

from .upgrade_support import (
    UpgradeError, atomic, available_space, digest, file_hash, preflight, private_read, validate_plan,
)

MODULES = ('installation_guard.py', 'upgrade_support.py', 'upgrade_backup.py',
           'upgrade_execute.py', 'upgrade_metadata.py', 'upgrade_command.py',
           'upgrade_acceptance.py', 'upgrade_probe.py')


def inspect_plan(path, backup_dir=None):
    envelope = private_read(path)
    plan = validate_plan(envelope)
    preflight(plan)
    directory = Path(backup_dir or (Path(plan['installation']).parent / 'backups' /
                                   ('upgrade-' + uuid.uuid4().hex))).expanduser().resolve()
    roots = [plan['installation'], plan['environment'], plan['control_dir'], *plan['states'],
             *(c['path'] for c in plan['configs'])]
    if any(directory.is_relative_to(p) or Path(p).is_relative_to(directory) for p in roots):
        raise UpgradeError('backup_scope_overlap', 'Backup directory must be outside installation, environment and state.')
    if directory.exists() or directory.is_symlink():
        raise UpgradeError('backup_exists', 'Choose a new backup directory; existing backups are never overwritten.')
    return plan, directory


def prepare(path, review_token, confirmation_note, backup_dir=None):
    plan, directory = inspect_plan(path, backup_dir)
    if review_token != digest(plan) or not isinstance(confirmation_note, str) or not confirmation_note.strip():
        raise UpgradeError('confirmation_required', 'Review the exact execution token and provide a confirmation note.')
    envelope = {'plan': plan, 'review_token': review_token}
    available_space(directory, 1024 * 1024, 64 * 1024 * 1024)
    directory.mkdir(mode=0o700, parents=True)
    directory.chmod(0o700)
    package = directory / 'runner/hpc_mcp'
    package.mkdir(parents=True, mode=0o700)
    (package / '__init__.py').write_text('"""Frozen upgrade runtime; standard library only."""\n')
    files = {}
    for name in MODULES:
        target = package / name
        shutil.copyfile(Path(__file__).with_name(name), target)
        target.chmod(0o400)
        files[name] = file_hash(target)
    entry = directory / 'runner/run.py'
    entry.write_text("import sys\nfrom pathlib import Path\n"
                     "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
                     "from hpc_mcp.upgrade_execute import main\nsys.exit(main())\n")
    entry.chmod(0o400)
    from .upgrade_backup import durable_tree
    durable_tree(directory / 'runner')
    value = {'schema_version': 1, 'transaction': uuid.uuid4().hex, 'envelope': envelope,
             'confirmation_note': confirmation_note.strip(), 'bundle_files': files,
             'stage': 'prepared', 'active': True, 'complete': False, 'operation': 'apply',
             'mutation_started': False, 'verified': False, 'events': []}
    atomic(directory / 'journal.json', value)
    return directory


def runner_argv(directory, action, wait_seconds=300):
    # -S prevents editable hooks or half-installed site packages loading before the runner.
    return [getattr(sys, '_base_executable', sys.executable), '-I', '-S',
            str(Path(directory) / 'runner/run.py'), action, '--transaction', str(directory),
            '--wait-seconds', str(wait_seconds)]


def main():
    parser = argparse.ArgumentParser(description='Standalone pinned upgrade and recovery', allow_abbrev=False)
    parser.add_argument('action', choices=['apply', 'resume', 'rollback', 'abort', 'status'])
    parser.add_argument('--plan')
    parser.add_argument('--transaction')
    parser.add_argument('--backup-dir')
    parser.add_argument('--review-token')
    parser.add_argument('--confirmation-note')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--wait-seconds', type=int, default=300)
    args = parser.parse_args()
    try:
        if not 0 <= args.wait_seconds <= 86400:
            raise UpgradeError('invalid_wait', 'wait-seconds must be between 0 and 86400.')
        if args.action == 'apply':
            if not args.plan or args.transaction:
                raise UpgradeError('invalid_arguments', 'Apply needs --plan, not --transaction.')
            plan, directory = inspect_plan(args.plan, args.backup_dir)
            if args.dry_run:
                from .installation_guard import InstallationControl
                from .upgrade_backup import estimate
                status = InstallationControl(plan['installation'], plan['environment'], plan['control_dir']).status()
                needed = estimate(plan)
                space = directory.parent
                while not space.exists():
                    space = space.parent
                free = shutil.disk_usage(space).free
                result = {'ok': True, 'dry_run': True, 'review_token': digest(plan),
                          'backup_dir': str(directory), 'users': status['users'],
                          'blockers_before_exclusive': status['blockers'],
                          'source_commit': plan['source_commit'], 'target_commit': plan['target_commit'],
                          'client_reload_required': True, 'installation_modified': False,
                          'estimated_backup_bytes': needed, 'free_bytes': free,
                          'space_sufficient': free >= needed + 64 * 1024 * 1024,
                          'verification': plan.get('verification', 'quick'),
                          'automatic_execution_available': not plan['full_verification_required']
                              or plan.get('verification') == 'full'}
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            directory = prepare(args.plan, args.review_token, args.confirmation_note, args.backup_dir)
        else:
            if not args.transaction or args.plan or args.backup_dir:
                raise UpgradeError('invalid_arguments', 'Recovery/status needs only --transaction and explicit action.')
            directory = Path(args.transaction).expanduser().resolve()
        os.execv(runner_argv(directory, args.action, args.wait_seconds)[0],
                 runner_argv(directory, args.action, args.wait_seconds))
    except (UpgradeError, OSError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': getattr(error, 'code', 'upgrade_unavailable'),
                          'message': str(error) if isinstance(error, UpgradeError)
                          else 'Cannot safely prepare the upgrade; inspect paths and installation state.'}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
