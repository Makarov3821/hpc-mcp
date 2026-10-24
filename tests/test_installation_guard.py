"""Real local lock, handoff, bootstrap and crash recovery tests; no remote services."""

import asyncio
import fcntl
import json
import os
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from hpc_mcp.installation_guard import (
    GuardError, InstallationControl, _open, _read, _write, canonical, installation_path,
    process_identity, same_process, startup_paths, invocation,
)

SOURCE = str(Path(__file__).resolve().parents[1] / 'src')
LEASE_PROCESS = """
import json,sys
from hpc_mcp.installation_guard import InstallationControl
p=json.loads(sys.argv[1]); c=InstallationControl(**p)
l=c.acquire('serve',sys.argv[2],sys.argv[3]); print('ready',flush=True)
sys.stdin.readline(); l.close()
"""


class InstallationGuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.code = self.root / 'install'
        self.env = self.root / 'venv'
        self.code.mkdir(); self.env.mkdir()
        self.control = InstallationControl(self.code, self.env, self.root / 'control')
        self.state = self.root / 'state'
        self.config = self.root / 'clusters.toml'

    def spawn(self, script, args=(), environment=None, descriptors=()):
        process = subprocess.Popen([sys.executable, '-u', '-c', script, *map(str, args)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=environment or dict(os.environ, PYTHONPATH=SOURCE), pass_fds=descriptors)
        def cleanup():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if not stream.closed:
                    stream.close()
        self.addCleanup(cleanup)
        return process

    def line(self, process):
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(10), 'Test child did not become ready')
        line = process.stdout.readline().strip()
        if not line and process.poll() is not None:
            self.fail('Test child exited: ' + process.stderr.read())
        return line

    def user(self, state=None, control=None):
        control = control or self.control
        value = dict(installation=control.installation, environment=control.environment,
                     root=str(control.root))
        process = self.spawn(LEASE_PROCESS, [json.dumps(value), state or self.state, self.config])
        self.assertEqual(self.line(process), 'ready')
        return process

    def gate(self):
        return self.control.begin('Synthetic approved maintenance')['token']

    def finish(self, process):
        process.stdin.write('exit\n'); process.stdin.flush()
        self.assertEqual(process.wait(timeout=5), 0)

    def test_multiple_clients_and_state_paths_are_registered_until_kernel_release(self):
        first = self.user()
        second = self.user(self.root / 'other-state')
        status = self.control.status()
        self.assertEqual(len(status['users']), 2)
        self.assertTrue(all(u['identity_verified'] for u in status['users']))
        self.assertEqual(set(status['scope']['states']),
                         {str(self.state), str(self.root / 'other-state')})
        self.assertTrue(all(u['config_path'] == str(self.config) for u in status['users']))
        self.finish(first); self.finish(second)
        self.assertEqual(self.control.status()['users'], [])
        self.assertEqual(list((self.control.root / 'users').iterdir()), [])

    def test_pending_gate_blocks_new_users_but_allows_control_during_drain(self):
        process = self.user()
        token = self.gate()
        with self.assertRaises(GuardError):
            self.control.acquire('cli', self.state)
        diagnostic = self.control.acquire('cli', self.state, drain_only=True)
        diagnostic.close()
        with self.assertRaises(GuardError):
            self.control.acquire('cli', self.root / 'unreviewed-state', drain_only=True)
        self.assertFalse(self.control.status()['ready_for_exclusive'])
        self.finish(process)
        self.assertTrue(self.control.status()['ready_for_exclusive'])
        self.assertNotIn(token, json.dumps(self.control.status()))
        with self.control.exclusive(token):
            with self.assertRaises(GuardError):
                self.control.acquire('cli', self.state, drain_only=True)
        self.assertEqual(self.control.status()['gate']['phase'], 'awaiting_reopen')
        with self.assertRaises(GuardError):
            self.control.resolve(token, 'cancel')
        result = self.control.resolve(token, 'reopen', 'Synthetic inspection completed')
        self.assertFalse(result['upgrade_verified'])
        self.assertIsNone(self.control.status()['gate'])

    def test_cross_installation_state_alias_is_rejected_and_unrelated_installation_is_free(self):
        self.state.mkdir()
        alias = self.root / 'state-alias'; alias.symlink_to(self.state, target_is_directory=True)
        process = self.user()
        other = InstallationControl(self.root / 'other-code', self.root / 'other-env', self.control.root)
        with self.assertRaises(GuardError) as error:
            other.acquire('serve', alias)
        self.assertEqual(error.exception.code, 'state_installation_conflict')
        token = self.gate()
        unrelated = other.acquire('serve', self.root / 'independent-state')
        unrelated.close()
        self.control.resolve(token, 'cancel')
        self.finish(process)

    def test_shared_environment_is_included_in_upgrade_scope(self):
        other = InstallationControl(self.root / 'other-code', self.env, self.control.root)
        process = self.user(control=other)
        token = self.gate()
        self.assertEqual(len(self.control.status()['users']), 1)
        with self.assertRaises(GuardError):
            other.acquire('serve', self.root / 'new-state')
        with self.assertRaises(GuardError):
            other.begin('Competing maintenance')
        self.finish(process)
        self.control.resolve(token, 'cancel')

    def test_unknown_identity_is_not_expired_or_treated_as_pid_reuse_completion(self):
        lease = self.control.acquire('serve', self.state)
        path = self.control.root / 'users' / (lease.record['lease_id'] + '.json')
        value = _read(path)
        value['process']['start_ticks'] += 1
        value['created_at'] = '1970-01-01T00:00:00+00:00'
        _write(path, value)
        token = self.gate()
        status = self.control.status()
        self.assertIn('unknown_process_identity', status['blockers'])
        self.assertFalse(status['ready_for_exclusive'])
        lease.close()
        self.assertEqual(self.control.status()['users'], [])
        self.control.resolve(token, 'cancel')

    def test_crashed_user_releases_kernel_locks_without_manual_registry_deletion(self):
        process = self.user()
        token = self.gate()
        process.kill(); process.wait(timeout=5)
        self.assertEqual(self.control.status()['users'], [])
        with self.control.exclusive(token):
            pass
        self.control.resolve(token, 'reopen', 'Test child exited without task operations')

    def test_unregistered_kernel_lock_blocks_readiness(self):
        fd = _open(self.control.resource_path('code:' + self.control.installation))
        fcntl.flock(fd, fcntl.LOCK_SH)
        try:
            token = self.gate()
            self.assertIn('unregistered_lock_holder', self.control.status()['blockers'])
            with self.assertRaises(GuardError):
                with self.control.exclusive(token):
                    self.fail('An unregistered lock must prevent entry')
        finally:
            os.close(fd)
        self.assertTrue(self.control.status()['ready_for_exclusive'])
        self.control.resolve(token, 'cancel')

    def test_crashed_exclusive_owner_leaves_gate_closed_until_explicit_recovery(self):
        token = self.gate()
        script = """
import json,sys
from hpc_mcp.installation_guard import InstallationControl
c=InstallationControl(**json.loads(sys.argv[1]))
with c.exclusive(sys.argv[2]):
    print('exclusive',flush=True); sys.stdin.readline()
"""
        kwargs = dict(installation=self.control.installation, environment=self.control.environment,
                      root=str(self.control.root))
        process = self.spawn(script, [json.dumps(kwargs), token])
        self.assertEqual(self.line(process), 'exclusive')
        with self.assertRaises(GuardError):
            self.control.resolve(token, 'recover', 'Owner still alive')
        process.kill(); process.wait(timeout=5)
        self.assertEqual(self.control.status()['gate']['phase'], 'exclusive')
        with self.assertRaises(GuardError):
            self.control.acquire('serve', self.state)
        with self.assertRaises(GuardError):
            self.control.resolve(token, 'cancel')
        self.control.resolve(token, 'recover', 'Inspected abandoned test window; no code was replaced')
        with self.assertRaises(GuardError):
            self.control.resolve(token, 'cancel')
        with self.control.exclusive(token):
            pass
        self.control.resolve(token, 'reopen', 'Test state reverified')

    def test_exclusive_exception_and_stale_tokens_do_not_clear_a_new_gate(self):
        token = self.gate()
        with self.assertRaises(RuntimeError):
            with self.control.exclusive(token):
                raise RuntimeError('Synthetic failure')
        self.assertEqual(self.control.status()['gate']['phase'], 'recovery_required')
        self.control.resolve(token, 'recover', 'Synthetic inspection')
        with self.control.exclusive(token):
            pass
        self.control.resolve(token, 'reopen', 'Synthetic verification')
        new = self.gate()
        with self.assertRaises(GuardError):
            self.control.resolve(token, 'cancel')
        self.assertIsNotNone(self.control.status()['gate'])
        self.control.resolve(new, 'cancel')

    def test_pending_sync_and_coordinator_database_state_block_exclusive_without_writes(self):
        self.state.mkdir()
        lease = self.control.acquire('cli', self.state); lease.close()
        database = self.state / 'history.sqlite3'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE operations (data TEXT)')
            db.execute('INSERT INTO operations VALUES (?)', ('{"state":"running"}',))
            db.execute('CREATE TABLE monitor_runtime (id INTEGER, data TEXT)')
            db.execute('INSERT INTO monitor_runtime VALUES (1,?)', ('{"state":"starting"}',))
        before = database.read_bytes()
        token = self.gate()
        status = self.control.status()
        self.assertTrue(any(b.startswith('sync_not_finished:') for b in status['blockers']))
        self.assertTrue(any(b.startswith('coordinator_not_stopped:') for b in status['blockers']))
        self.assertEqual(database.read_bytes(), before)
        with self.assertRaises(GuardError):
            with self.control.exclusive(token):
                self.fail('Unresolved task operations must block')
        self.control.resolve(token, 'cancel')

    def test_legacy_module_process_is_detected_but_not_signalled(self):
        package = self.code / 'src/hpc_mcp'; package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / '__main__.py').write_text("import sys\nprint('legacy',flush=True)\nsys.stdin.readline()\n")
        process = subprocess.Popen([sys.executable, '-u', '-m', 'hpc_mcp', '--state-dir',
            str(self.state), 'serve'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, PYTHONPATH=str(self.code / 'src')))
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.addCleanup(lambda: [s.close() for s in (process.stdin, process.stdout, process.stderr)])
        self.assertEqual(self.line(process), 'legacy')
        token = self.gate()
        status = self.control.status()
        self.assertEqual(status['unregistered_users'][0]['pid'], process.pid)
        self.assertIn('unregistered_or_unknown_users', status['blockers'])
        self.assertIsNone(process.poll())
        self.finish(process)
        self.assertEqual(self.control.status()['unregistered_users'], [])
        self.control.resolve(token, 'cancel')

    def test_legacy_console_without_import_path_is_unknown_not_inferred_from_cwd(self):
        unrelated = self.root / 'unrelated'
        package = unrelated / 'hpc_mcp'; package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        script = self.root / 'hpc-mcp'
        script.write_text("import sys\nprint('legacy-console',flush=True)\nsys.stdin.readline()\n")
        process = subprocess.Popen([sys.executable, '-u', str(script)], cwd=unrelated,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, PYTHONPATH=''))
        def cleanup():
            if process.poll() is None:
                process.kill(); process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.addCleanup(cleanup)
        self.assertEqual(self.line(process), 'legacy-console')
        token = self.gate()
        unknown = self.control.status()['unregistered_users']
        self.assertTrue(any(u['pid'] == process.pid and u['status'] == 'unknown' for u in unknown))
        self.assertFalse(self.control.status()['ready_for_exclusive'])
        self.finish(process)
        self.control.resolve(token, 'cancel')

    def test_handoff_survives_pending_gate_and_parent_descriptor_close(self):
        control = InstallationControl(root=self.control.root)
        lease = control.acquire('worker', self.state, self.config, reserved=True)
        token = control.begin('Synthetic handoff drain')['token']
        script = """
import sys
from hpc_mcp.installation_guard import using,current_status
with using('worker',sys.argv[1]):
    print('adopted' if current_status()['enforced'] else 'unprotected',flush=True)
    sys.stdin.readline()
"""
        environment = lease.handoff_environment(dict(os.environ, PYTHONPATH=SOURCE,
                                                     HPC_MCP_CONTROL_DIR=str(control.root)))
        process = self.spawn(script, [self.state], environment, tuple(lease.descriptors))
        lease.transfer(process.pid); lease.close()
        self.assertEqual(self.line(process), 'adopted')
        self.assertEqual(control.status()['users'][0]['process']['pid'], process.pid)
        self.assertFalse(control.status()['ready_for_exclusive'])
        self.finish(process)
        self.assertEqual(control.status()['users'], [])
        control.resolve(token, 'cancel')

    def test_legacy_isolation_flags_do_not_trust_ignored_cwd_or_pythonpath(self):
        import venv
        environment = self.root / 'isolated-venv'
        venv.EnvBuilder(with_pip=False).create(environment)
        library = environment / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}'
        package = library / 'site-packages/hpc_mcp'; package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / '__main__.py').write_text("import sys\nprint('isolated',flush=True)\nsys.stdin.readline()\n")
        unrelated = self.root / 'misleading-cwd'
        fake = unrelated / 'hpc_mcp'; fake.mkdir(parents=True)
        (fake / '__init__.py').write_text('')
        control = InstallationControl(environment, environment, self.control.root)
        for flags in (['-I'], ['-E', '-P']):
            with self.subTest(flags=flags):
                process = subprocess.Popen([str(environment / 'bin/python'), *flags, '-m', 'hpc_mcp'],
                    cwd=unrelated, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True,
                    env=dict(os.environ, PYTHONPATH=str(unrelated)))
                try:
                    self.assertEqual(self.line(process), 'isolated')
                    users = control.status()['unregistered_users']
                    user = next(u for u in users if u['pid'] == process.pid)
                    self.assertEqual(user['status'], 'unknown')
                    self.assertIsNone(user['installation'])
                    self.finish(process)
                finally:
                    if process.poll() is None:
                        process.kill(); process.wait(timeout=5)
                    for stream in (process.stdin, process.stdout, process.stderr):
                        stream.close()

    def test_bootstrap_blocks_before_business_imports_and_database_creation(self):
        control = InstallationControl(root=self.control.root)
        token = control.begin('Synthetic entrypoint gate')['token']
        script = """
import sys,json
sys.argv=['hpc-mcp','--state-dir',sys.argv[1],'list']
from hpc_mcp.bootstrap import main
try: main()
except SystemExit as e:
    print(json.dumps({'exit':e.code,'business_loaded':'hpc_mcp.jobs' in sys.modules or 'hpc_mcp.cli' in sys.modules}))
"""
        process = self.spawn(script, [self.state],
            dict(os.environ, PYTHONPATH=SOURCE, HPC_MCP_CONTROL_DIR=str(control.root)))
        output, error = process.communicate(timeout=10)
        lines = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(lines[0]['error'], 'upgrade_pending')
        self.assertEqual(lines[1], {'exit': 75, 'business_loaded': False})
        self.assertFalse(self.state.exists())
        old_console = """
import sys,json
sys.argv=['hpc-mcp','--state-dir',sys.argv[1],'list']
from hpc_mcp.cli import main
try: main()
except SystemExit as e:
    print(json.dumps({'exit':e.code,'business_loaded':'hpc_mcp.config' in sys.modules or 'hpc_mcp.jobs' in sys.modules}))
"""
        result = subprocess.run([sys.executable, '-c', old_console, str(self.state)],
            capture_output=True, text=True, timeout=10,
            env=dict(os.environ, PYTHONPATH=SOURCE, HPC_MCP_CONTROL_DIR=str(control.root)))
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]),
                         {'exit': 75, 'business_loaded': False})
        for module in ('hpc_mcp.worker', 'hpc_mcp.coordinator'):
            result = subprocess.run([sys.executable, '-m', module, str(self.state), 'synthetic'],
                capture_output=True, text=True, timeout=10,
                env=dict(os.environ, PYTHONPATH=SOURCE, HPC_MCP_CONTROL_DIR=str(control.root)))
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertEqual(json.loads(result.stderr)['error'], 'upgrade_pending')
        self.assertFalse(self.state.exists())
        control.resolve(token, 'cancel')

    def test_symlink_malformed_record_and_untrusted_handoff_fail_closed(self):
        unsafe = self.root / 'alias-control'; unsafe.symlink_to(self.control.root, target_is_directory=True)
        with self.assertRaises(GuardError):
            InstallationControl(self.code, self.env, unsafe)
        path = self.control.root / 'gates' / (self.control.id + '.json')
        path.write_text('{"protocol":1,"phase":"draining"}'); path.chmod(0o600)
        with self.assertRaises(GuardError):
            self.control.acquire('serve', self.state)
        path.unlink()
        from hpc_mcp.installation_guard import adopt
        with self.assertRaises(GuardError):
            adopt(self.control, '{"lease_id":"bad","fds":[0,1,2]}', 'worker', self.state)

    def test_process_identity_uses_start_time_boot_namespace_and_argument_digest(self):
        current = process_identity()
        self.assertTrue(same_process(current, current))
        for field in ('start_ticks', 'boot_id', 'pid_namespace', 'argv_sha256'):
            changed = dict(current, **{field: 'different'})
            self.assertFalse(same_process(current, changed))

    def test_startup_path_parsing_does_not_confuse_option_values_with_actions(self):
        state, config, action = startup_paths(
            ['--config=serve', '--state-dir', 'state', 'serve', '--tool-profile', 'advanced'], self.root)
        self.assertEqual(config, str(self.root / 'serve'))
        self.assertEqual(state, str(self.root / 'state'))
        self.assertEqual(action, 'serve')
        self.assertEqual(canonical(self.root / 'a/../state'), state)
        for args, expected in ((['python', '-u', '/bin/hpc-mcp'], ('script', 2)),
                               (['python', '-X', 'dev', '/bin/hpc-mcp'], ('script', 3)),
                               (['python', '-u', '-m', 'hpc_mcp'], ('module', 3)),
                               (['python', '-c', 'hpc-mcp'], ('code', 2))):
            self.assertEqual(invocation(args), expected)

    def test_coordinator_stops_on_gate_without_starting_new_work(self):
        from hpc_mcp.jobs import JobService
        from hpc_mcp.monitor import MonitorService
        control = InstallationControl(root=self.control.root)
        with patch.dict(os.environ, HPC_MCP_CONTROL_DIR=str(control.root)):
            monitor = MonitorService(JobService({}, self.state))
            monitor.start({'poll_interval_seconds': 5})
            self.addCleanup(monitor.stop)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and monitor.runtime().get('state') != 'running':
                time.sleep(0.03)
            self.assertEqual(monitor.runtime()['state'], 'running')
            token = control.begin('Synthetic coordinator drain')['token']
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and monitor.runtime().get('state') != 'stopped':
                time.sleep(0.03)
            self.assertEqual(monitor.runtime()['state'], 'stopped')
            before = monitor.runtime()
            with self.assertRaises(GuardError):
                monitor.start()
            self.assertEqual(monitor.runtime(), before)
            control.resolve(token, 'cancel')


try:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
except ImportError:
    Client = None


@unittest.skipIf(Client is None, 'install the mcp extra for real protocol checks')
class InstallationDrainProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_drain_blocks_mutations_and_connections_preserving_history_in_both_modes(self):
        import shutil
        import sysconfig
        import venv
        from hpc_mcp.history import History, now
        for mode in ('auto', 'legacy'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / 'checkout'
                source.mkdir()
                shutil.copytree(SOURCE, source / 'src',
                                ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
                shutil.copyfile(Path(SOURCE).parent / 'pyproject.toml', source / 'pyproject.toml')
                environment = root / 'venv'
                venv.EnvBuilder(with_pip=False).create(environment)
                python = str(environment / 'bin/python')
                control = InstallationControl(source, environment, root / 'control')
                config = root / 'clusters.toml'
                state = root / 'state'
                run = {'run_id': 'r_' + 'a' * 32, 'created_at': now(),
                       'phase': 'prepared', 'state': 'unknown'}
                History(state).add(run)
                env = dict(os.environ, HPC_MCP_CONTROL_DIR=str(control.root),
                    PYTHONPATH=os.pathsep.join([str(source / 'src'), sysconfig.get_path('purelib')]))
                args = ['-m', 'hpc_mcp', '--config', str(config), '--state-dir', str(state), 'serve']
                params = StdioServerParameters(command=python, args=args, env=env, cwd=str(root))
                async def call(client, name, arguments=None):
                    result = await client.call_tool(name, arguments or {})
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content
                async with Client(params, mode=mode) as client:
                    version = await call(client, 'server_version')
                    self.assertTrue(version['installation_lock_enforced'])
                    await call(client, 'cluster_configure', {'cluster': 'lab', 'settings': {
                        'ssh_host': 'unused', 'scheduler': 'lsf', 'work_root': '/unused'}})
                    before = config.read_bytes()
                    status = await call(client, 'installation_status')
                    self.assertEqual(len(status['users']), 1)
                    token = control.begin('Synthetic user-approved drain')['token']
                    rejected = await client.call_tool('cluster_configure', {
                        'cluster': 'new', 'settings': {'ssh_host': 'other'}})
                    self.assertTrue(rejected.is_error)
                    self.assertIn('upgrade_pending', ' '.join(
                        getattr(item, 'text', '') for item in rejected.content))
                    self.assertEqual(config.read_bytes(), before)
                    status = await call(client, 'installation_status')
                    self.assertFalse(status['ready_for_exclusive'])
                    self.assertNotIn(token, json.dumps(status))
                    self.assertEqual((await call(client, 'job_get', {'run_id': run['run_id']}))['run'], run)
                    await call(client, 'monitor_stop')
                    blocked = subprocess.run([python, *args], input='', env=env, cwd=root,
                        capture_output=True, text=True, timeout=10)
                    self.assertEqual(blocked.returncode, 75)
                    self.assertEqual(json.loads(blocked.stderr)['error'], 'upgrade_pending')
                # SDK transport shutdown can return before its child releases kernel leases.
                # Wait for observed release; never infer quiescence from the client context alone.
                deadline = time.monotonic() + 5
                status = control.status()
                while not status['ready_for_exclusive'] and time.monotonic() < deadline:
                    await asyncio.sleep(0.03)
                    status = control.status()
                self.assertTrue(status['ready_for_exclusive'], status)
                with control.exclusive(token):
                    blocked = subprocess.run([python, '-m', 'hpc_mcp', '--version'],
                        env=env, cwd=root, capture_output=True, text=True, timeout=10)
                    self.assertEqual(blocked.returncode, 75)
                control.resolve(token, 'reopen', 'Synthetic source and history verification passed')
                async with Client(params, mode=mode) as client:
                    self.assertEqual((await call(client, 'job_get', {'run_id': run['run_id']}))['run'], run)
                    self.assertFalse((await call(client, 'server_version'))[
                        'installation_control']['draining'])
