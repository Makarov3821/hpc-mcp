"""Independent backups and preservation checks; task history is never auto-restored."""

import os
from pathlib import Path
import shutil
import sqlite3
import stat

from .upgrade_support import MARKER, UpgradeError, config_snapshot, file_hash, git


def manifest(root):
    root = Path(root)
    if not root.exists():
        return None
    result = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in sorted(dirs + files):
            path = Path(directory) / name
            if name == MARKER or name.endswith('.sqlite3-shm'):
                if name in dirs:
                    dirs.remove(name)
                continue
            info = path.lstat()
            entry = {'path': path.relative_to(root).as_posix(),
                     'mode': stat.S_IMODE(info.st_mode)}
            if stat.S_ISLNK(info.st_mode):
                entry.update(kind='link', target=os.readlink(path))
                if name in dirs:
                    dirs.remove(name)
            elif stat.S_ISDIR(info.st_mode):
                entry.update(kind='directory')
            elif stat.S_ISREG(info.st_mode):
                entry.update(kind='file', size=info.st_size, sha256=file_hash(path))
            else:
                raise UpgradeError('unsupported_backup_entry', 'Backup scope contains a special file.')
            result.append(entry)
    return sorted(result, key=lambda e: e['path'])


def size(root):
    total = 0
    if not Path(root).exists():
        return total
    for directory, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def estimate(plan):
    result = sum(size(p) for p in [plan['environment'], *plan['states']])
    result += sum((Path(p) / 'history.sqlite3').stat().st_size
                  for p in plan['states'] if (Path(p) / 'history.sqlite3').exists())
    objects = dict(line.split(': ', 1) for line in git(plan, 'count-objects', '-v').splitlines())
    return result + 2048 * (int(objects.get('size', 0)) + int(objects.get('size-pack', 0)))


def copy_tree(source, destination):
    shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copy2,
                    ignore=shutil.ignore_patterns(MARKER, '*.sqlite3-shm'))
    if manifest(source) != manifest(destination):
        raise UpgradeError('backup_mismatch', 'Independent backup verification failed.')


def durable_tree(directory):
    for root, _, files in os.walk(directory, followlinks=False):
        for name in files:
            path = Path(root) / name
            if path.is_symlink():
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def backup(plan, directory, include_environment=True):
    directory = Path(directory)
    directory.mkdir(mode=0o700)
    environment = directory / 'environment'
    if include_environment:
        copy_tree(plan['environment'], environment)
    states = []
    for index, name in enumerate(plan['states']):
        path = Path(name)
        record = {'source': name, 'exists': path.exists(), 'backup': None}
        if path.exists():
            target = directory / f'state-{index}'
            copy_tree(path, target)
            record.update(backup=str(target), manifest=manifest(target))
            database = path / 'history.sqlite3'
            if database.exists():
                consistent = directory / f'history-{index}.sqlite3'
                source = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
                dest = sqlite3.connect(consistent)
                try:
                    source.backup(dest)
                    if dest.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                        raise UpgradeError('database_backup_invalid', 'Database backup failed integrity checks.')
                finally:
                    dest.close(); source.close()
                consistent.chmod(0o600)
                record['consistent_database'] = str(consistent)
        states.append(record)
    configs = []
    for index, item in enumerate(plan['configs']):
        entry = dict(item)
        if item['exists']:
            target = directory / f'config-{index}'
            shutil.copy2(item['path'], target)
            target.chmod(0o600)
            if file_hash(target) != item['sha256']:
                raise UpgradeError('configuration_changed', 'Configuration changed during backup.')
            entry['backup'] = str(target)
        configs.append(entry)
    result = {'directory': str(directory), 'states': states, 'configs': configs, 'complete': True}
    if include_environment:
        bundle = directory / 'source.bundle'
        git(plan, 'bundle', 'create', str(bundle), 'HEAD')
        git(plan, 'bundle', 'verify', str(bundle))
        bundle.chmod(0o600)
        result.update(environment=str(environment), environment_manifest=manifest(environment),
                      source_bundle=str(bundle), source_bundle_sha256=file_hash(bundle))
    durable_tree(directory)
    return result


def preservation(plan, evidence):
    if config_snapshot(c['path'] for c in evidence['configs']) != [
        {k: c[k] for k in ('path', 'exists', 'sha256')} for c in evidence['configs']]:
        raise UpgradeError('configuration_changed', 'Configuration changed; no task data will be restored automatically.')
    for state in evidence['states']:
        current = manifest(state['source'])
        expected = state.get('manifest') if state['exists'] else None
        if current != expected:
            raise UpgradeError('task_state_changed', 'Task state changed; keep backups and inspect before reopening.')


def restore_environment(plan, evidence, transaction):
    source = Path(evidence['environment'])
    expected = evidence['environment_manifest']
    if manifest(source) != expected:
        raise UpgradeError('backup_changed', 'Environment backup is incomplete or changed.')
    current = Path(plan['environment'])
    if current.is_symlink():
        raise UpgradeError('environment_conflict', 'Environment root became a symlink; inspect it before recovery.')
    staging = current.parent / ('.hpc-mcp-environment-' + transaction + '-restore')
    retired = current.parent / ('.hpc-mcp-environment-' + transaction + '-retired')
    if current.exists() and manifest(current) == expected:
        return {'restored': True, 'retired': str(retired) if retired.exists() else None}
    if staging.exists() and manifest(staging) != expected:
        for attempt in range(1, 17):
            candidate = staging.with_name(staging.name + f'-{attempt}')
            if not candidate.exists() or manifest(candidate) == expected:
                staging = candidate
                break
        else:
            raise UpgradeError('restore_staging_limit', 'Inspect retained partial restore attempts before retrying.')
    if not staging.exists():
        copy_tree(source, staging)
    durable_tree(staging)
    if current.exists():
        if retired.exists():
            raise UpgradeError('environment_conflict', 'Current and retired environments conflict; inspect both.')
        current.rename(retired)
        fd = os.open(current.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    staging.rename(current)
    fd = os.open(current.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if manifest(current) != expected:
        raise UpgradeError('restore_failed', 'Restored environment failed verification.')
    return {'restored': True, 'retired': str(retired) if retired.exists() else None}
