"""Stdlib-only upgrade plan, journal, command and recovery primitives."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time

MARKER = '.hpc-mcp-upgrade.json'
# Protocol 2 requires acceptance before reopening; v1 executors only checked dependencies.
RECOVERY_PROTOCOL = 2
UPGRADE_BUDGETS = {
    'wait_seconds': (300, 0, 86400), 'reserve_bytes': (64 * 1024**2, 0, 2**50),
    'install_seconds': (900, 1, 86400), 'probe_seconds': (120, 1, 86400),
    'regression_seconds': (1800, 1, 604800),
}
PROTECTED_FDS = ()
OFFICIAL = {'https://github.com/Makarov3821/hpc-mcp',
            'https://github.com/Makarov3821/hpc-mcp.git',
            'git@github.com:Makarov3821/hpc-mcp.git'}


class UpgradeError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def file_hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def command_window(descriptors):
    global PROTECTED_FDS
    previous = PROTECTED_FDS
    PROTECTED_FDS = tuple(descriptors)
    try:
        yield
    finally:
        PROTECTED_FDS = previous


def private_read(path, limit=2 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise UpgradeError('unsafe_record', 'Upgrade records must be private regular files.')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise UpgradeError('record_limit', 'Upgrade record exceeded its size limit.')
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise UpgradeError('invalid_record', 'Duplicate JSON keys are not allowed.')
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=pairs)


def atomic(path, value):
    import tempfile
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.upgrade-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def recovery_check(installation, environment, state=None):
    for root in {installation, environment, *([state] if state else [])}:
        marker = Path(root) / MARKER
        if marker.exists() or marker.is_symlink():
            raise UpgradeError('upgrade_recovery_required',
                               'A durable upgrade marker blocks startup; inspect the standalone '
                               'upgrade status/recovery command before loading business modules.')


def create_marker(path, value):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if private_read(path) != value:
            raise UpgradeError('recovery_marker_conflict', 'Another transaction owns the durable marker.')
        return
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush(); os.fsync(stream.fileno())
    directory = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def fingerprint(path):
    path = Path(path)
    info = path.stat()
    return {'path': str(path.absolute()), 'realpath': str(path.resolve()),
            'device': info.st_dev, 'inode': info.st_ino,
            'size': info.st_size, 'mtime_ns': info.st_mtime_ns,
            'sha256': file_hash(path)}


def command(argv, timeout=300, log=None):
    """No shell, no prompts; capture bounded private output and reap process groups."""
    import tempfile
    if log:
        fd = os.open(log, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        output_file = os.fdopen(fd, 'w+b')
    else:
        output_file = tempfile.TemporaryFile()
    with output_file as output:
        environment = dict(os.environ, GIT_TERMINAL_PROMPT='0',
                           PIP_DISABLE_PIP_VERSION_CHECK='1')
        protected = bool(PROTECTED_FDS)
        actual = ([getattr(sys, '_base_executable', sys.executable), '-I', '-S',
                   str(Path(__file__).with_name('upgrade_command.py')), str(os.getpid()),
                   str(timeout), json.dumps(PROTECTED_FDS), json.dumps(argv)] if protected else argv)
        process = subprocess.Popen(actual, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=True, env=environment,
            pass_fds=PROTECTED_FDS)
        deadline = time.monotonic() + timeout + (5 if protected else 0)
        try:
            while process.poll() is None:
                if time.monotonic() > deadline or os.fstat(output.fileno()).st_size > 2 * 1024 * 1024:
                    raise UpgradeError('command_limit', 'Upgrade command timed out or exceeded output limit.')
                time.sleep(0.03)
        except BaseException:
            if protected:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()
            else:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            raise
        output.seek(0)
        raw = output.read(2 * 1024 * 1024 + 1)
    if process.returncode:
        raise UpgradeError('command_failed', 'Upgrade command failed; inspect its private stage log.')
    return raw.decode('utf-8')


def git(plan, *args, log=None):
    return command([plan['git']['path'], '-C', plan['installation'],
                    '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args], log=log).strip()


def validate_plan(envelope):
    if not isinstance(envelope, dict):
        raise UpgradeError('invalid_plan', 'Expected an execution plan envelope.')
    value = envelope.get('execution_plan', envelope)
    plan = value.get('plan') if isinstance(value, dict) else None
    if not isinstance(plan, dict) or value.get('review_token') != digest(plan) \
            or plan.get('schema_version') != 1:
        raise UpgradeError('invalid_plan', 'Upgrade plan schema or exact review token is invalid.')
    required = {'schema_version', 'installation', 'environment', 'control_dir', 'source_commit',
                'target_commit', 'target_metadata_sha256', 'origin', 'branch', 'python', 'git',
                'states', 'configs', 'tool_profile', 'minimum_python', 'full_verification_required'}
    if set(plan) - {'verification', 'budgets'} != required or type(plan['schema_version']) is not int \
            or type(plan['full_verification_required']) is not bool:
        raise UpgradeError('invalid_plan', 'Unsupported fields or invalid execution requirements.')
    budgets = plan.get('budgets', {})
    if not isinstance(budgets, dict) or set(budgets) - UPGRADE_BUDGETS.keys():
        raise UpgradeError('invalid_plan', 'Unknown upgrade budget.')
    for key, val in budgets.items():
        _, low, high = UPGRADE_BUDGETS[key]
        if type(val) is not int or not low <= val <= high:
            raise UpgradeError('invalid_plan', f'Invalid upgrade budget {key}.')
    if plan.get('verification', 'quick') not in ('quick', 'full'):
        raise UpgradeError('invalid_plan', 'Verification must be quick or full.')
    import re
    for key in ('source_commit', 'target_commit', 'target_metadata_sha256'):
        size = 64 if key.endswith('sha256') else 40
        if not isinstance(plan.get(key), str) or not re.fullmatch('[0-9a-f]{' + str(size) + '}', plan[key]):
            raise UpgradeError('invalid_plan', 'Upgrade commit or metadata binding is invalid.')
    if plan.get('origin') not in OFFICIAL or plan.get('branch') != 'main':
        raise UpgradeError('invalid_plan', 'Only official main source installations are supported.')
    for key in ('installation', 'environment', 'control_dir'):
        path = plan.get(key)
        if not isinstance(path, str) or '\0' in path or not Path(path).is_absolute() \
                or str(Path(path).resolve()) != path:
            raise UpgradeError('invalid_plan', 'Upgrade paths must be canonical absolute paths.')
    for key in ('states', 'configs'):
        if not isinstance(plan.get(key), list) or len(plan[key]) > 64:
            raise UpgradeError('invalid_plan', 'Upgrade scope is invalid.')
        for item in plan[key]:
            if key == 'configs' and (not isinstance(item, dict)
                                    or type(item.get('exists')) is not bool):
                raise UpgradeError('invalid_plan', 'Configuration binding is invalid.')
            if key == 'configs' and (set(item) != {'path', 'exists', 'sha256'}
                    or (item['exists'] and not isinstance(item['sha256'], str))
                    or (not item['exists'] and item['sha256'] is not None)):
                raise UpgradeError('invalid_plan', 'Configuration fingerprint is invalid.')
            path = item if key == 'states' else item.get('path')
            if not isinstance(path, str) or not Path(path).is_absolute() \
                    or '\0' in path or str(Path(path).resolve()) != path:
                raise UpgradeError('invalid_plan', 'Upgrade data paths must be canonical.')
    if plan.get('tool_profile') not in ('batch', 'advanced'):
        raise UpgradeError('invalid_plan', 'The target tool profile must be explicit.')
    for key in ('python', 'git'):
        if not isinstance(plan.get(key), dict) or not Path(plan[key].get('path', '')).is_absolute():
            raise UpgradeError('invalid_plan', 'Bound executables are missing.')
    if not isinstance(plan['minimum_python'], list) or len(plan['minimum_python']) != 2 \
            or any(type(n) is not int or not 0 <= n <= 100 for n in plan['minimum_python']):
        raise UpgradeError('invalid_plan', 'Python version requirement is invalid.')
    return plan


def config_snapshot(paths):
    result = []
    for name in sorted(set(paths)):
        path = Path(name)
        if path.exists() and not path.is_file():
            raise UpgradeError('invalid_configuration', 'Configuration paths must be regular files.')
        result.append({'path': str(path), 'exists': path.exists(),
                       'sha256': file_hash(path) if path.exists() else None})
    return result


def preflight(plan, allowed_heads=None, check_python=True, check_configs=True):
    for key in ('python', 'git'):
        if key == 'python' and not check_python:
            continue
        if fingerprint(plan[key]['path']) != plan[key]:
            raise UpgradeError('executable_changed', 'A bound executable changed after planning.')
    if check_python and not (Path(plan['environment']) / 'pyvenv.cfg').is_file():
        raise UpgradeError('unsupported_environment', 'Automatic updates require a dedicated virtual environment.')
    if check_python:
        raw = command([plan['python']['path'], '-I', '-c',
            'import json,sys; print(json.dumps({"prefix":sys.prefix,"version":list(sys.version_info[:2])}))'])
        runtime = json.loads(raw)
        if str(Path(runtime['prefix']).resolve()) != plan['environment'] \
                or runtime['version'] < plan['minimum_python']:
            raise UpgradeError('runtime_changed', 'Python environment or version differs from the approved scope.')
    source, environment = Path(plan['installation']), Path(plan['environment'])
    if source.is_relative_to(environment):
        raise UpgradeError('overlapping_scope', 'Source checkout must be outside the virtual environment.')
    for name in plan['states']:
        state = Path(name)
        if state == source or environment.is_relative_to(state) or state.is_relative_to(environment):
            raise UpgradeError('overlapping_scope', 'Task state must not overlap environment or checkout roots.')
    if any(Path(c['path']).is_relative_to(environment) for c in plan['configs']):
        raise UpgradeError('overlapping_scope', 'Configuration must be outside the virtual environment.')
    if git(plan, 'branch', '--show-current') != 'main' \
            or git(plan, 'remote', 'get-url', 'origin') != plan['origin']:
        raise UpgradeError('source_changed', 'Branch or official origin changed after planning.')
    if git(plan, 'rev-parse', 'HEAD') not in (allowed_heads or [plan['source_commit']]):
        raise UpgradeError('source_changed', 'Checkout commit changed after planning.')
    if git(plan, 'status', '--porcelain', '--untracked-files=normal', '--', '.',
           ':!' + MARKER, ':!.hpc-mcp-environment-*'):
        raise UpgradeError('dirty_checkout', 'Preserve local changes before upgrading or recovering.')
    if check_configs and config_snapshot(c['path'] for c in plan['configs']) != plan['configs']:
        raise UpgradeError('configuration_changed', 'Configuration changed after planning; generate a new plan.')
    for name in plan['states']:
        if Path(name).exists() and not Path(name).is_dir():
            raise UpgradeError('invalid_state', 'Task state paths must be directories.')
    tracked = git(plan, 'ls-files', '-z').split('\0')
    validate_tracked(plan, tracked)


def validate_tracked(plan, tracked):
    source = Path(plan['installation'])
    configs = {c['path'] for c in plan['configs']}
    for relative in tracked:
        if not relative:
            continue
        path = source / relative
        if path.name == MARKER or path.parts[len(source.parts)].startswith('.hpc-mcp-environment-'):
            raise UpgradeError('reserved_path_tracked', 'Git tracks a reserved upgrade recovery path.')
        if str(path) in configs or any(path.is_relative_to(s) for s in [
                *plan['states'], plan['environment'], plan['control_dir']]):
            raise UpgradeError('data_tracked_by_git', 'Git checkout would overlap task state or configuration.')


def available_space(path, needed, reserve):
    current = Path(path)
    while not current.exists():
        current = current.parent
    if shutil.disk_usage(current).free < needed + reserve:
        raise UpgradeError('insufficient_space', 'Not enough free space for independent upgrade backups.')
