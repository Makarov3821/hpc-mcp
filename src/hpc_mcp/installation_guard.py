"""Linux local installation coordination. Import only stdlib before admission.

Locks coordinate cooperating processes owned by one OS user. This is not an
authentication boundary or a distributed lock for shared installations on other hosts.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import uuid

PROTOCOL = 1
MAX_JSON = 64 * 1024
MAX_USERS = 2048
HANDOFF = 'HPC_MCP_GUARD_HANDOFF'
_current = None


class GuardError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code

    def result(self):
        return {'ok': False, 'error': self.code, 'message': str(self)}


def canonical(path):
    return str(Path(path).expanduser().resolve())


def installation_path():
    package = Path(__file__).resolve().parent
    source = package.parent.parent
    return str(source if package.parent.name == 'src' else Path(sys.prefix).resolve())


def stamp():
    return datetime.now(timezone.utc).isoformat()


def key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def process_identity(pid=None):
    pid = os.getpid() if pid is None else pid
    try:
        base = Path('/proc') / str(pid)
        owner = base.stat().st_uid
        raw = (base / 'stat').read_bytes()
        tail = raw.rsplit(b')', 1)[1].split()
        if tail[0] == b'Z':
            return None
        with (base / 'cmdline').open('rb') as stream:
            arguments = stream.read(MAX_JSON + 1)
        if len(arguments) > MAX_JSON:
            return None
        executable = (base / 'exe').stat()
        return {'pid': pid, 'uid': owner, 'start_ticks': int(tail[19]),
                'pid_namespace': (base / 'ns/pid').stat().st_ino,
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                'executable': os.readlink(base / 'exe'),
                'executable_inode': [executable.st_dev, executable.st_ino],
                'argv_sha256': hashlib.sha256(arguments).hexdigest()}
    except (OSError, ValueError, IndexError):
        return None


def same_process(left, right, command=True):
    fields = ['pid', 'uid', 'start_ticks', 'pid_namespace', 'boot_id']
    if command:
        fields += ['executable_inode', 'argv_sha256']
    return bool(left and right and all(left.get(k) == right.get(k) for k in fields))


def invocation(arguments):
    """Locate Python's entrypoint without treating interpreter option values as scripts."""
    if arguments and Path(arguments[0]).name == 'hpc-mcp':
        return 'console', 0
    index = 1
    while index < len(arguments):
        value = arguments[index]
        if value in ('-c', '-m'):
            return ('code' if value == '-c' else 'module'), index + 1
        if value == '--':
            return 'script', index + 1
        if value in ('-W', '-X', '--check-hash-based-pycs'):
            index += 2
        elif value.startswith('-'):
            index += 1
        else:
            return 'script', index
    return 'unknown', len(arguments)


def _open(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
            or info.st_nlink != 1 or info.st_mode & 0o077:
        os.close(fd)
        raise GuardError('unsafe_control_file', 'Control files must be private regular files.')
    return fd


def _lock(fd, mode):
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        raise GuardError('installation_in_use',
                         'An installation or state resource is in use.') from None


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
                or info.st_mode & 0o077 or info.st_nlink != 1:
            raise GuardError('unsafe_control_file',
                             'Control records must be private regular files.')
        raw = stream.read(MAX_JSON + 1)
    try:
        if len(raw) > MAX_JSON:
            raise ValueError()
        value = json.loads(raw)
        if not isinstance(value, dict) or type(value.get('protocol')) is not int \
                or value['protocol'] != PROTOCOL:
            raise ValueError()
        return value
    except (ValueError, RecursionError):
        raise GuardError('invalid_control_record',
                         'A control record needs explicit inspection.') from None


def _write(path, value):
    raw = json.dumps(dict(value, protocol=PROTOCOL), sort_keys=True).encode()
    if len(raw) > MAX_JSON:
        raise GuardError('control_limit',
                         'Control record limit exceeded; inspect registered paths.')
    fd, temporary = tempfile.mkstemp(prefix='.control-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class InstallationControl:
    def __init__(self, installation=None, environment=None, root=None):
        self.installation = canonical(installation or installation_path())
        self.environment = canonical(environment or sys.prefix)
        chosen = root or os.environ.get('HPC_MCP_CONTROL_DIR')
        if chosen and not Path(chosen).expanduser().is_absolute():
            raise GuardError('invalid_control_root', 'HPC_MCP_CONTROL_DIR must be absolute.')
        self.root = Path(chosen or (Path(tempfile.gettempdir()) / f'hpc-mcp-runtime-{os.getuid()}'))
        if self.root.is_symlink():
            raise GuardError('unsafe_control_root', 'Control root cannot be a symlink.')
        self.root = self.root.resolve()
        if (self.root.is_relative_to(self.installation)
                or self.root.is_relative_to(self.environment)):
            raise GuardError('invalid_control_root',
                             'Keep control files outside source and environment.')
        for directory in (self.root, self.root / 'locks', self.root / 'users',
                          self.root / 'gates', self.root / 'catalog'):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise GuardError('unsafe_control_root',
                                     'Control directories must be private and owned.')
            finally:
                os.close(fd)
        self.root = self.root.resolve()
        self.id = key(self.installation)

    @contextmanager
    def mutex(self):
        fd = _open(self.root / 'control.lock')
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    _lock(fd, fcntl.LOCK_EX)
                    break
                except GuardError:
                    if time.monotonic() >= deadline:
                        raise GuardError('control_busy',
                                         'Installation control is busy; retry later.')
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    def resource_path(self, resource):
        return self.root / 'locks' / (key(resource) + '.lock')

    def resources(self, states=(), environments=None):
        return sorted({'code:' + self.installation,
                       *('env:' + p for p in (environments or [self.environment])),
                       *('state:' + p for p in states)})

    def _catalog(self):
        value = _read(self.root / 'catalog' / (self.id + '.json')) or {
            'installation': self.installation, 'environments': [], 'states': [], 'configs': []}
        self._validate_scope(value)
        if value['installation'] != self.installation:
            raise GuardError('invalid_control_record', 'Installation inventory identity changed.')
        return value

    @staticmethod
    def _validate_scope(value):
        try:
            if (not isinstance(value['installation'], str)
                    or not Path(value['installation']).is_absolute()):
                raise ValueError()
            for field in ('environments', 'states', 'configs'):
                if not isinstance(value[field], list) or len(value[field]) > 64 or any(
                    not isinstance(p, str) or not Path(p).is_absolute() for p in value[field]
                ):
                    raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise GuardError('invalid_control_record',
                             'Installation scope needs inspection.') from None

    @classmethod
    def _validate_gate(cls, value):
        cls._validate_scope(value)
        if value.get('phase') not in (
            'draining', 'exclusive', 'recovery_required', 'awaiting_reopen') \
                or any(not isinstance(value.get(k), str) or len(value[k]) != 32
                       or any(c not in '0123456789abcdef' for c in value[k])
                       for k in ('token', 'gate_id')):
            raise GuardError('invalid_control_record', 'Maintenance gate needs inspection.')

    def _remember(self, state, config):
        value = self._catalog()
        users = self._users()
        for field, item in (('environments', self.environment),
                            ('states', state), ('configs', config)):
            active_field = {'environments': 'environment', 'states': 'state_dir',
                            'configs': 'config_path'}[field]
            # Forget only absent paths without a live lease; never remove state or expire users.
            active = {u[active_field] for u in users}
            value[field] = [p for p in value[field] if Path(p).exists() or p in active or p == item]
            if item and item not in value[field]:
                value[field].append(item)
            if len(value[field]) > 64:
                raise GuardError('control_limit',
                                 'Too many registered paths; inspect installation inventory.')
        _write(self.root / 'catalog' / (self.id + '.json'), value)

    def _gates(self):
        files = list((self.root / 'gates').glob('*.json'))
        if len(files) > MAX_USERS:
            raise GuardError('control_limit',
                             'Too many maintenance gates; inspect control records.')
        values = []
        for path in files:
            value = _read(path)
            if value:
                self._validate_gate(value)
                if path.stem != key(value['installation']):
                    raise GuardError('invalid_control_record', 'Maintenance gate path changed.')
                values.append(value)
        return values

    @staticmethod
    def related(value, installation, environment, state):
        return (value['installation'] == installation or environment in value['environments']
                or (state is not None and state in value['states']))

    def _admit(self, state, drain_only=False):
        for gate in self._gates():
            if self.related(gate, self.installation, self.environment, state) \
                    and not (drain_only and gate['phase'] == 'draining'
                             and self.environment in gate['environments']
                             and (state is None or state in gate['states'])):
                raise GuardError('upgrade_pending', 'Installation maintenance blocks new work; '
                                 'use the standalone installation_guard status command.')

    def _users(self):
        result = []
        files = list((self.root / 'users').glob('*.json'))
        if len(files) > MAX_USERS:
            raise GuardError('control_limit', 'Too many users; inspect control records.')
        for path in files:
            record = _read(path)
            if not record:
                continue
            try:
                expected_resources = sorted({'code:' + record['installation'],
                    'env:' + record['environment'], *(['state:' + record['state_dir']]
                                                     if record['state_dir'] else [])})
                if record['lease_id'] != path.stem or len(path.stem) != 32 \
                        or any(c not in '0123456789abcdef' for c in path.stem) \
                        or record['kind'] not in ('cli', 'serve', 'coordinator', 'worker') \
                        or record['status'] not in ('reserved', 'active') \
                        or type(record['process']['pid']) is not int \
                        or record['resources'] != expected_resources:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise GuardError('invalid_control_record',
                                 'User registration needs inspection.') from None
            lease = self.root / 'users' / (path.stem + '.lock')
            fd = _open(lease)
            try:
                try:
                    _lock(fd, fcntl.LOCK_EX)
                except GuardError:
                    identity = process_identity(record['process']['pid'])
                    record['identity_verified'] = same_process(record['process'], identity)
                    result.append(record)
                else:
                    # Kernel lock lifetime, not age, heartbeat or PID existence, proves release.
                    path.unlink(missing_ok=True)
                    lease.unlink(missing_ok=True)
            finally:
                os.close(fd)
        return result

    def acquire(self, kind, state=None, config=None, drain_only=False, reserved=False):
        state = canonical(state) if state else None
        config = canonical(config) if config else None
        from .upgrade_support import recovery_check, UpgradeError
        try:
            recovery_check(self.installation, self.environment, state)
        except UpgradeError as error:
            raise GuardError(error.code, str(error)) from None
        if state and (self.root.is_relative_to(state) or Path(state).is_relative_to(self.root)):
            raise GuardError('invalid_control_root', 'Separate control files from task state.')
        identity = process_identity()
        if identity is None:
            raise GuardError('process_identity_unknown', 'Linux process identity is unavailable.')
        descriptors = []
        with self.mutex():
            self._admit(state, drain_only)
            users = self._users()
            if state and any(u['state_dir'] == state and u['installation'] != self.installation
                             for u in users):
                raise GuardError('state_installation_conflict',
                                 'Another installation is using the same task state directory.')
            identifier = uuid.uuid4().hex
            resources = self.resources([state] if state else [])
            try:
                private = _open(self.root / 'users' / (identifier + '.lock'))
                descriptors.append(private)
                _lock(private, fcntl.LOCK_EX)
                for resource in resources:
                    fd = _open(self.resource_path(resource))
                    descriptors.append(fd)
                    _lock(fd, fcntl.LOCK_SH)
                self._remember(state, config)
                record = {'lease_id': identifier, 'installation': self.installation,
                          'environment': self.environment,
                          'state_dir': state, 'config_path': config,
                          'kind': kind, 'drain_only': drain_only, 'resources': resources,
                          'status': 'reserved' if reserved else 'active', 'process': identity,
                          'created_at': stamp()}
                _write(self.root / 'users' / (identifier + '.json'), record)
                return UseLease(self, record, descriptors)
            except BaseException:
                for fd in descriptors:
                    os.close(fd)
                (self.root / 'users' / (identifier + '.json')).unlink(missing_ok=True)
                (self.root / 'users' / (identifier + '.lock')).unlink(missing_ok=True)
                raise

    def _legacy(self, scope, users):
        """Read exact local process metadata only; never signal or search software directories."""
        verified = {u['process']['pid'] for u in users if u['identity_verified']}
        results = []
        for index, path in enumerate(Path('/proc').iterdir()):
            args = []
            same_uid = False
            if index > 65536:
                raise GuardError('process_inventory_unknown',
                                 'Local process inventory exceeded limit.')
            if (not path.name.isdigit() or int(path.name) in verified
                    or int(path.name) == os.getpid()):
                continue
            try:
                if path.stat().st_uid != os.getuid():
                    continue
                same_uid = True
                with (path / 'cmdline').open('rb') as stream:
                    raw = stream.read(MAX_JSON + 1)
                if len(raw) > MAX_JSON:
                    raise GuardError('process_inventory_unknown',
                                     'Process arguments exceeded limit.')
                args = [os.fsdecode(a) for a in raw.split(b'\0') if a]
                modules = {'hpc_mcp', 'hpc_mcp.cli', 'hpc_mcp.coordinator', 'hpc_mcp.worker'}
                entry_kind, entry_index = invocation(args)
                entry = args[entry_index] if entry_index < len(args) else None
                module = entry if entry_kind == 'module' and entry in modules else None
                console = entry_kind in ('console', 'script') and entry \
                    and Path(entry).name == 'hpc-mcp'
                if not module and not console:
                    continue
                cwd = Path(os.readlink(path / 'cwd'))
                inferred = None
                environment = None
                if args and Path(args[0]).is_absolute():
                    binary = Path(args[0])
                    if (binary.parent.name == 'bin'
                            and (binary.parent.parent / 'pyvenv.cfg').is_file()):
                        environment = canonical(binary.parent.parent)
                with (path / 'environ').open('rb') as stream:
                    environ = stream.read(256 * 1024 + 1)
                if len(environ) > 256 * 1024:
                    raise GuardError('process_inventory_unknown',
                                     'Process environment exceeded limit.')
                entries = dict(item.split(b'=', 1) for item in environ.split(b'\0') if b'=' in item)
                roots = ([] if console or '-I' in args or '-P' in args
                         or entries.get(b'PYTHONSAFEPATH')
                         else [str(cwd)])
                pythonpath = entries.get(b'PYTHONPATH', b'')
                if pythonpath and '-I' not in args and '-E' not in args:
                    roots += os.fsdecode(pythonpath).split(os.pathsep)
                for entry in roots:
                    candidate = (cwd / entry).resolve()
                    if (candidate / 'hpc_mcp/__init__.py').is_file():
                        inferred = str(candidate.parent if candidate.name == 'src' else candidate)
                        break
                # A venv path alone does not prove which editable checkout supplies the module.
                remaining = args[entry_index + 1:]
                if module in ('hpc_mcp.coordinator', 'hpc_mcp.worker') and remaining:
                    state = canonical(cwd / remaining[0])
                else:
                    state, _, _ = startup_paths(remaining, cwd, entries)
                if inferred == self.installation or environment in scope['environments'] \
                        or state in scope['states'] or inferred is None:
                    results.append({'pid': int(path.name), 'installation': inferred,
                                    'environment': environment, 'state_dir': state,
                                    'module': module or 'hpc-mcp',
                                    'identity': process_identity(int(path.name)),
                                    'status': 'unregistered' if inferred else 'unknown'})
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (PermissionError, ValueError, OSError):
                # A recognizable HPC process whose metadata cannot be inspected stays unknown.
                if same_uid and (not args or any(a in ('hpc_mcp', 'hpc_mcp.worker',
                                                       'hpc_mcp.coordinator') for a in args)):
                    results.append({'pid': int(path.name), 'status': 'unknown'})
        return results

    def _scope(self, gate=None):
        return gate or dict(self._catalog(), environments=sorted(set(
            self._catalog()['environments'] + [self.environment])))

    def _inspect(self, gate=None):
        scope = self._scope(gate)
        all_users = self._users()
        users = [u for u in all_users if self.related(scope, u['installation'],
                                                     u['environment'], u['state_dir'])]
        legacy = self._legacy(scope, all_users)
        blockers = []
        if users:
            blockers.append('active_users' if all(u['identity_verified'] for u in users)
                            else 'unknown_process_identity')
        if legacy:
            blockers.append('unregistered_or_unknown_users')
        if not users and not legacy:
            blockers.extend(self._database_blockers(scope['states']))
        return scope, users, legacy, blockers

    @staticmethod
    def _database_blockers(states):
        import sqlite3
        from contextlib import closing
        blockers = []
        for state in states:
            database = Path(state) / 'history.sqlite3'
            if not database.exists():
                continue
            try:
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                             timeout=0.1)) as db:
                    tables = {r[0] for r in db.execute(
                        'SELECT name FROM sqlite_master WHERE type="table"')}
                    if 'monitor_runtime' in tables:
                        row = db.execute('SELECT data FROM monitor_runtime WHERE id=1').fetchone()
                        if row and json.loads(row[0]).get('state') in (
                            'starting', 'running', 'stopping'):
                            blockers.append('coordinator_not_stopped:' + state)
                    if 'operations' in tables and db.execute(
                        "SELECT 1 FROM operations WHERE json_extract(data,'$.state') "
                        "IN ('queued','running') LIMIT 1").fetchone():
                        blockers.append('sync_not_finished:' + state)
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                blockers.append('operation_state_unknown:' + state)
        return blockers

    def status(self):
        with self.mutex():
            gate = _read(self.root / 'gates' / (self.id + '.json'))
            if gate:
                self._validate_gate(gate)
            scope, users, legacy, blockers = self._inspect(gate)
            if gate and gate['phase'] == 'draining' and not blockers:
                descriptors = []
                try:
                    for resource in self.resources(gate['states'], gate['environments']):
                        fd = _open(self.resource_path(resource))
                        descriptors.append(fd)
                        _lock(fd, fcntl.LOCK_EX)
                except GuardError:
                    blockers.append('unregistered_lock_holder')
                finally:
                    for fd in descriptors:
                        os.close(fd)
            public_gate = {k: v for k, v in gate.items() if k != 'token'} if gate else None
            return {'ok': True, 'protocol': PROTOCOL, 'scope': scope if not gate else {
                k: gate[k] for k in ('installation', 'environments', 'states', 'configs')},
                'control_dir': str(self.root), 'gate': public_gate,
                'users': users, 'unregistered_users': legacy, 'blockers': blockers,
                'ready_for_exclusive': bool(gate and gate['phase'] == 'draining' and not blockers),
                'scope_limit': 'cooperative same-host Linux processes; no remote job cancellation'}

    def begin(self, reason, states=()):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ValueError('reason must be a nonempty string of at most 2000 characters')
        with self.mutex():
            if _read(self.root / 'gates' / (self.id + '.json')):
                raise GuardError('maintenance_exists',
                                 'An existing maintenance gate needs inspection.')
            scope = self._scope()
            scope['states'] = sorted(set(scope['states'] + [canonical(s) for s in states]))
            if len(scope['states']) > 64:
                raise GuardError('control_limit', 'Too many maintenance state paths.')
            # Sharing dependencies or state with another maintenance must not create two owners.
            for other in self._gates():
                if other['installation'] == self.installation \
                        or set(other['environments']) & set(scope['environments']) \
                        or set(other['states']) & set(scope['states']):
                    raise GuardError('maintenance_exists',
                                     'A related maintenance gate already exists.')
            gate = {**scope, 'gate_id': uuid.uuid4().hex, 'token': uuid.uuid4().hex,
                    'phase': 'draining', 'reason': reason.strip(), 'created_at': stamp(),
                    'owner': process_identity()}
            _write(self.root / 'gates' / (self.id + '.json'), gate)
        return {'ok': True, 'token': gate['token'], 'status': self.status()}

    def _gate(self, token):
        gate = _read(self.root / 'gates' / (self.id + '.json'))
        if not gate or not isinstance(token, str) or gate['token'] != token:
            raise GuardError('maintenance_token_invalid', 'Maintenance token is stale or invalid.')
        self._validate_gate(gate)
        return gate

    @contextmanager
    def exclusive(self, token):
        descriptors = []
        with self.mutex():
            gate = self._gate(token)
            if gate['phase'] != 'draining':
                raise GuardError('maintenance_recovery_required',
                                 'Inspect and recover the existing window.')
            _, _, _, blockers = self._inspect(gate)
            if blockers:
                raise GuardError('installation_not_drained',
                                 'Users or unresolved operations still block maintenance.')
            try:
                for resource in self.resources(gate['states'], gate['environments']):
                    fd = _open(self.resource_path(resource))
                    descriptors.append(fd)
                    _lock(fd, fcntl.LOCK_EX)
                gate.update(phase='exclusive', owner=process_identity(), exclusive_at=stamp())
                _write(self.root / 'gates' / (self.id + '.json'), gate)
            except BaseException:
                for fd in descriptors:
                    os.close(fd)
                raise
        failed = True
        try:
            yield dict(gate, exclusive_fds=tuple(descriptors))
            failed = False
        finally:
            try:
                with self.mutex():
                    current = self._gate(token)
                    current.update(phase='recovery_required' if failed else 'awaiting_reopen')
                    _write(self.root / 'gates' / (self.id + '.json'), current)
            finally:
                for fd in descriptors:
                    os.close(fd)

    def resolve(self, token, action, note=None):
        with self.mutex():
            gate = self._gate(token)
            if action == 'cancel' and (gate['phase'] != 'draining' or 'exclusive_at' in gate):
                raise GuardError('maintenance_recovery_required',
                                 'An entered window cannot be cancelled blindly.')
            if action in ('recover', 'reopen'):
                if not isinstance(note, str) or not note.strip() or len(note) > 2000:
                    raise ValueError('Recovery or reopen requires an explicit inspection note.')
                if action == 'reopen' and gate['phase'] != 'awaiting_reopen':
                    raise GuardError('maintenance_recovery_required',
                                     'Recover and verify before reopening.')
                if action == 'reopen' and self._inspect(gate)[3]:
                    raise GuardError('installation_not_drained',
                                     'Unresolved users or operations block reopening.')
                descriptors = []
                try:
                    for resource in self.resources(gate['states'], gate['environments']):
                        fd = _open(self.resource_path(resource))
                        descriptors.append(fd)
                        _lock(fd, fcntl.LOCK_EX)
                finally:
                    for fd in descriptors:
                        os.close(fd)
            if action == 'recover':
                gate.update(phase='draining', recovery_note=note, recovered_at=stamp())
                _write(self.root / 'gates' / (self.id + '.json'), gate)
            elif action in ('cancel', 'reopen'):
                (self.root / 'gates' / (self.id + '.json')).unlink()
                directory = os.open(self.root / 'gates', os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            else:
                raise ValueError('action must be cancel, recover or reopen')
        return {'ok': True, 'action': action, 'upgrade_verified': False,
                'note': 'Gate coordination only; no code, dependency or '
                        'task data recovery was performed.'}


class UseLease:
    def __init__(self, control, record, descriptors):
        self.control = control
        self.record = record
        self.descriptors = descriptors
        self.transferred = False

    def draining(self):
        from .upgrade_support import recovery_check, UpgradeError
        try:
            recovery_check(self.record['installation'], self.record['environment'],
                           self.record['state_dir'])
        except UpgradeError:
            return True
        with self.control.mutex():
            return any(self.control.related(g, self.record['installation'],
                self.record['environment'], self.record['state_dir'])
                for g in self.control._gates())

    def close(self):
        if not self.descriptors:
            return
        try:
            if not self.transferred:
                with self.control.mutex():
                    path = self.control.root / 'users' / (self.record['lease_id'] + '.json')
                    value = _read(path)
                    if value and same_process(value['process'], process_identity(), command=False):
                        path.unlink(missing_ok=True)
                        path.with_suffix('.lock').unlink(missing_ok=True)
        finally:
            for fd in self.descriptors:
                os.close(fd)
            self.descriptors = []

    def handoff_environment(self, environment):
        return dict(environment, **{HANDOFF: json.dumps({
            'lease_id': self.record['lease_id'], 'fds': self.descriptors,
            'control_dir': str(self.control.root)})})

    def transfer(self, pid):
        with self.control.mutex():
            path = self.control.root / 'users' / (self.record['lease_id'] + '.json')
            value = _read(path)
            if not value:
                raise GuardError('handoff_lost', 'Child lease registration disappeared.')
            if value['status'] == 'active' and value['process']['pid'] != pid:
                raise GuardError('handoff_invalid', 'Child lease belongs to a different process.')
            if value['status'] == 'reserved':
                value.update(expected_pid=pid)
                _write(path, value)
            self.transferred = True


def adopt(control, raw, kind, state):
    try:
        handoff = json.loads(raw)
        identifier = handoff['lease_id']
        if len(identifier) != 32 or any(c not in '0123456789abcdef' for c in identifier):
            raise ValueError()
        fds = handoff['fds']
        if canonical(handoff['control_dir']) != str(control.root) or not isinstance(fds, list) \
                or len(fds) > 8 or any(type(fd) is not int or fd < 3 for fd in fds):
            raise ValueError()
        with control.mutex():
            path = control.root / 'users' / (identifier + '.json')
            value = _read(path)
            if not value or value['status'] != 'reserved' or value['kind'] != kind \
                    or value['installation'] != control.installation \
                    or value['environment'] != control.environment \
                    or value['state_dir'] != canonical(state):
                raise ValueError()
            if value.get('expected_pid') is not None:
                if value['expected_pid'] != os.getpid():
                    raise ValueError()
            elif value['process']['pid'] != os.getppid():
                raise ValueError()
            paths = [control.root / 'users' / (identifier + '.lock'),
                     *(control.resource_path(r) for r in value['resources'])]
            if len(paths) != len(fds):
                raise ValueError()
            for fd, expected in zip(fds, paths):
                actual = os.fstat(fd)
                info = expected.stat(follow_symlinks=False)
                if (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError()
                os.set_inheritable(fd, False)
            # Do not trust environment variables without the matching live private lock.
            _lock(fds[0], fcntl.LOCK_EX)
            for fd in fds[1:]:
                _lock(fd, fcntl.LOCK_SH)
            value.update(status='active', process=process_identity(), adopted_at=stamp())
            if value['process'] is None:
                raise ValueError()
            _write(path, value)
            return UseLease(control, value, fds)
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        raise GuardError('handoff_invalid',
                         'Inherited installation lease is invalid; inspect the '
                         'operation.') from None


@contextmanager
def using(kind, state=None, config=None, drain_only=False):
    global _current
    if _current is not None:
        yield _current
        return
    control = InstallationControl()
    inherited = os.environ.pop(HANDOFF, None)
    lease = adopt(control, inherited, kind, state) if inherited else control.acquire(
        kind, state, config, drain_only)
    _current = lease
    try:
        yield lease
    finally:
        _current = None
        lease.close()


@contextmanager
def child_lease(kind, state, config=None):
    control = _current.control if _current else InstallationControl()
    lease = control.acquire(kind, state, config, reserved=True)
    try:
        yield lease
    finally:
        lease.close()


def current_status():
    if _current is None:
        return {'enforced': False, 'reason': 'not entered through a protected process entrypoint'}
    return {'enforced': True, 'protocol': PROTOCOL, 'lease_id': _current.record['lease_id'],
            'control_dir': str(_current.control.root),
            'installation': _current.control.installation,
            'environment': _current.control.environment,
            'draining': _current.draining()}


def draining():
    return bool(_current and _current.draining())


def default_config_name(cwd):
    cwd = Path(cwd)
    return 'clusters.toml' if not (cwd / 'config.toml').exists() and (cwd / 'clusters.toml').exists() else 'config.toml'


def startup_paths(arguments, cwd=None, environment=None):
    cwd = Path(cwd or Path.cwd())
    env = environment or {os.fsencode(k): os.fsencode(v) for k, v in os.environ.items()}
    state = os.fsdecode(env.get(b'HPC_MCP_STATE', b'.hpc-mcp'))
    config = os.fsdecode(env.get(b'HPC_MCP_CONFIG', os.fsencode(default_config_name(cwd))))
    action = 'cli'
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        option, equal, value = argument.partition('=')
        if option in ('--config', '--state-dir', '--approval-policy'):
            if not equal:
                index += 1
                if index >= len(arguments):
                    break
                value = arguments[index]
            if option == '--config':
                config = value
            elif option == '--state-dir':
                state = value
        else:
            action = argument
            break
        index += 1
    def absolute(value):
        return canonical(cwd / Path(value).expanduser())
    return absolute(state), absolute(config), action


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Standalone installation maintenance coordination',
                                     allow_abbrev=False)
    parser.add_argument('--installation')
    parser.add_argument('--environment')
    parser.add_argument('--control-dir')
    parser.add_argument('--state-dir', action='append', default=[])
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('status')
    sub.add_parser('begin').add_argument('--reason', required=True)
    for action in ('cancel', 'recover', 'reopen'):
        command = sub.add_parser(action)
        command.add_argument('--token', required=True)
        if action != 'cancel':
            command.add_argument('--note', required=True)
    args = parser.parse_args()
    try:
        control = InstallationControl(args.installation, args.environment, args.control_dir)
        if args.action == 'status':
            result = control.status()
        elif args.action == 'begin':
            result = control.begin(args.reason, args.state_dir)
        else:
            result = control.resolve(args.token, args.action, getattr(args, 'note', None))
    except GuardError as error:
        result = error.result()
    except (OSError, ValueError):
        result = {'ok': False, 'error': 'control_unavailable',
                  'message': 'Cannot safely inspect installation control; '
                             'check paths and permissions.'}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
