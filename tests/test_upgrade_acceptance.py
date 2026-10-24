"""Actual disposable acceptance and client reload evidence, without cluster access."""

from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import unittest
from types import SimpleNamespace

import test_upgrade_executor as executor_tests
from hpc_mcp.upgrade import prepare, runner_argv
from hpc_mcp.upgrade_probe import database
from hpc_mcp.upgrade_report import report
from hpc_mcp.upgrade_support import MARKER, UpgradeError, atomic, digest, file_hash, private_read


class UpgradeAcceptanceTests(unittest.TestCase):
    setUp = executor_tests.UpgradeExecutorTests.setUp
    git = executor_tests.UpgradeExecutorTests.git
    commit = executor_tests.UpgradeExecutorTests.commit
    cli_fixture = executor_tests.UpgradeExecutorTests.cli_fixture

    def target(self, *, mode='quick', profile='batch', tests=None, required=None):
        self.cli_fixture()
        self.git('checkout', '--detach', self.plan['target_commit'])
        if tests is not None:
            folder = self.code / 'tests'; folder.mkdir(exist_ok=True)
            (folder / 'test_fixture.py').write_text(tests)
        path = self.code / 'src/hpc_mcp/upgrade_metadata.json'
        metadata = json.loads(path.read_text())
        if required is not None:
            metadata['required_upgrade_checks'] = required
        path.write_text(json.dumps(metadata))
        self.git('add', '.'); self.commit('Local acceptance requirements')
        self.plan.update(target_commit=self.git('rev-parse', 'HEAD'),
            target_metadata_sha256=file_hash(path), verification=mode, tool_profile=profile,
            full_verification_required=bool(required and 'full' in required))
        self.git('checkout', 'main')
        self.envelope['review_token'] = digest(self.plan)
        atomic(self.planfile, self.envelope)
        return prepare(self.planfile, digest(self.plan), 'Exact local fixture upgrade', self.root / 'backup')

    def execute(self, directory, action='apply'):
        result = subprocess.run(runner_argv(directory, action, 0), capture_output=True,
                                text=True, timeout=90)
        value = json.loads(result.stdout)
        if not value['ok']:
            logs = '\n'.join(p.read_text() for p in directory.glob('*probe*.log'))
            value['test_log'] = logs
        return value

    def acceptance(self, directory):
        value = private_read(directory / 'journal.json')
        return private_read(value['verification_report'])

    def register_application(self):
        from hpc_mcp.applications import ApplicationService
        from hpc_mcp.config import load_config
        from hpc_mcp.jobs import JobService
        bundle = self.root / 'bundle'; bundle.mkdir()
        (bundle / 'original').mkdir()
        (bundle / 'original/submit.sh').write_text('bsub < job.sh\n')
        (bundle / 'handler.py').write_text('raise RuntimeError("must never execute during upgrade")\n')
        (bundle / 'manifest.json').write_text(json.dumps({'interface_version': 1,
            'application': 'fixture', 'scheduler': 'lsf', 'clusters': ['lab'],
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}))
        # Preserve a pre-existing trusted choice; acceptance must not invent or switch modes.
        (self.state / 'handler-runner.json').write_text('{"mode":"trusted"}')
        apps = ApplicationService(JobService(load_config(self.config), self.state))
        record = apps.install(bundle)['application']
        packet = apps.review_request('fixture', 1, 'author')['review_request']
        apps.review_submit('fixture', 1, record['review_token'], {
            'reviewer_session': 'reviewer', 'fresh_context': True, 'verdict': 'pass',
            'checks': {k: 'Synthetic gate evidence; handler must not execute.' for k in packet['required_checks']},
            'differences': [], 'unresolved': [], 'allowed_changes': []})
        apps.activate('fixture', 1, record['review_token'], 'Synthetic exact application approval')
        return apps

    def test_active_application_bindings_and_dynamic_discovery_without_handler_execution(self):
        directory = self.target(profile='advanced')
        self.register_application()
        result = self.execute(directory)
        self.assertTrue(result['ok'], result)
        checks = {c['name']: c for c in self.acceptance(directory)['checks']}
        self.assertEqual(checks['configuration_history_bindings']['detail']['active_versions'], 1)
        self.assertEqual(checks['handler_runner']['detail']['existing_trusted_states'], 1)
        self.assertFalse(checks['handler_runner']['detail']['handler_code_executed'])

    def test_stale_registered_binding_blocks_acceptance_and_preserves_state(self):
        directory = self.target()
        apps = self.register_application()
        record, path = apps.record('fixture', 1)
        record['cluster_settings']['lab'] = '0' * 64
        apps.atomic(path / 'record.json', record)
        before = (path / 'record.json').read_bytes()
        result = self.execute(directory)
        self.assertFalse(result['ok'])
        self.assertEqual(self.acceptance(directory)['checks'][-1]['name'], 'configuration_history_bindings')
        self.assertEqual((path / 'record.json').read_bytes(), before)

    def test_quick_real_sdk_in_advanced_mode_preserves_exact_live_data(self):
        directory = self.target(profile='advanced')
        before = (self.state / 'history.sqlite3').read_bytes()
        config = self.config.read_bytes()
        value = self.execute(directory)
        self.assertTrue(value['ok'], value)
        result = self.acceptance(directory)
        self.assertEqual(result['status'], 'passed')
        checks = {c['name']: c for c in result['checks']}
        self.assertEqual(checks['official_sdk']['detail']['modes'], ['auto', 'legacy'])
        self.assertEqual(checks['official_sdk']['detail']['profile'], 'advanced')
        self.assertEqual(checks['full_regression']['status'], 'skipped')
        self.assertTrue(all('seconds' in c for c in result['checks']))
        self.assertEqual((self.state / 'history.sqlite3').read_bytes(), before)
        self.assertEqual(self.config.read_bytes(), config)
        self.assertFalse(value['client_reload_verified'])
        self.assertEqual(result['cluster_read_only']['status'], 'skipped')
        self.assertEqual(result['real_computation']['status'], 'skipped')

    def test_full_runs_actual_target_suite_and_reports_skips_and_counts(self):
        tests = ('import unittest\nclass Regression(unittest.TestCase):\n'
                 ' def test_pass(self): self.assertEqual(2+2,4)\n'
                 ' @unittest.skip("optional test fixture")\n'
                 ' def test_optional(self): pass\n')
        directory = self.target(mode='full', tests=tests, required=['history', 'sdk', 'full'])
        value = self.execute(directory)
        self.assertTrue(value['ok'], value)
        check = next(c for c in self.acceptance(directory)['checks'] if c['name'] == 'full_regression')
        self.assertEqual(check['tests_run'], 2)
        self.assertEqual(check['skipped'], 1)
        self.assertEqual(check['failures'], 0)
        self.assertTrue(Path(check['log']).exists())

    def test_full_failure_keeps_report_and_durable_recovery_gate(self):
        tests = ('import unittest\nclass Regression(unittest.TestCase):\n'
                 ' def test_failure(self): self.fail("synthetic regression")\n')
        directory = self.target(mode='full', tests=tests)
        result = self.execute(directory)
        self.assertFalse(result['ok'], result)
        value = self.acceptance(directory)
        self.assertEqual(value['status'], 'failed')
        self.assertEqual(value['checks'][-1]['name'], 'full_regression')
        self.assertEqual(value['checks'][-1]['failures'], 1)
        self.assertTrue((self.code / MARKER).exists())
        self.assertEqual(self.control.status()['gate']['phase'], 'recovery_required')

    def test_metadata_required_isolation_cannot_be_silently_skipped(self):
        directory = self.target(required=['handler_runner'])
        # The probe receives the real preconfigured trusted mode; no fallback is permitted.
        (self.state / 'handler-runner.json').write_text('{"mode":"trusted"}')
        result = self.execute(directory)
        self.assertFalse(result['ok'], result)
        checks = self.acceptance(directory)['checks']
        self.assertEqual(checks[-1]['name'], 'handler_runner')
        self.assertEqual(checks[-1]['status'], 'failed')

    def test_runtime_reload_report_requires_exact_current_connection_and_unchanged_evidence(self):
        directory = self.target()
        result = self.execute(directory)
        self.assertTrue(result['ok'], result)
        observed = {'reload_required': False, 'process': {
            'pid': 123, 'started_at': 'observed-now', 'installation': {
                'checkout': str(self.code), 'commit': self.plan['target_commit']},
            'tool_profile': {'effective': 'batch'}}, 'installation_control': {
                'enforced': True, 'environment': str(self.env)}}
        runtime = SimpleNamespace(describe=lambda: deepcopy(observed))
        current = report(directory, runtime, self.state, self.config)
        self.assertTrue(current['client_reload_verified'])
        self.assertEqual(current['client_reload']['scope'], 'this_connection_only')
        observed['process']['installation']['commit'] = self.plan['source_commit']
        self.assertFalse(report(directory, runtime, self.state, self.config)['client_reload_verified'])
        observed['process']['installation']['commit'] = self.plan['target_commit']
        self.assertFalse(report(directory, runtime, self.root / 'wrong-state', self.config)['client_reload_verified'])
        self.assertFalse(report(directory)['client_reload_verified'])
        path = Path(private_read(directory / 'journal.json')['verification_report'])
        path.write_text('{}')
        with self.assertRaises(UpgradeError):
            report(directory, runtime, self.state, self.config)

    def test_full_selection_is_bound_into_plan_and_unsupported_checks_are_rejected(self):
        from hpc_mcp.upgrade_metadata import parse_metadata
        from hpc_mcp.upgrade_plans import execution_plan
        self.cli_fixture()
        # Read the pinned object because main still points at the old fixture source.
        metadata = json.loads(self.git('show', self.plan['target_commit'] + ':src/hpc_mcp/upgrade_metadata.json'))
        metadata['required_upgrade_checks'] = ['full']
        guard = {'enforced': True, 'installation': str(self.code), 'environment': str(self.env),
                 'control_dir': str(self.control.root)}
        local = {'checkout': str(self.code), 'python': self.plan['python']['path'],
                 'commit': self.plan['source_commit'], 'origin': self.plan['origin']}
        target = {'metadata': metadata, 'sha256': self.plan['target_metadata_sha256'],
                  'target_commit': self.plan['target_commit']}
        migration = {'target_effective_tool_profile': 'batch'}
        quick = execution_plan(local, target, migration, self.state, self.config, guard)
        self.assertEqual(quick['error'], 'full_verification_required')
        full = execution_plan(local, target, migration, self.state, self.config, guard, 'full')
        self.assertTrue(full['available'], full)
        self.assertEqual(full['plan']['verification'], 'full')
        self.assertTrue(full['plan']['full_verification_required'])
        target['metadata'] = dict(metadata, upgrade_recovery_protocol=1)
        old = execution_plan(local, target, migration, self.state, self.config, guard, 'full')
        self.assertEqual(old['error'], 'target_protocol_unknown')
        # Conversely, the frozen 16D runner must reject this target before changing code.
        from hpc_mcp.upgrade_execute import Runner
        directory = prepare(self.planfile, digest(self.plan), 'Reviewed local protocol boundary',
                            self.root / 'protocol-backup')
        runner = Runner(directory)
        with unittest.mock.patch('hpc_mcp.upgrade_execute.RECOVERY_PROTOCOL', 1):
            with self.assertRaises(UpgradeError) as rejected:
                runner.verify_target()
        self.assertEqual(rejected.exception.code, 'target_protocol_unknown')
        for required in (['arbitrary-script'], ['sdk', 'sdk'], 'sdk'):
            with self.subTest(required=required), self.assertRaises(ValueError):
                parse_metadata(json.dumps(dict(metadata, required_upgrade_checks=required)).encode())

    def test_upgrade_report_real_client_observes_reloaded_installation(self):
        import asyncio
        from mcp import Client
        from mcp.client.stdio import StdioServerParameters
        directory = self.target()
        self.assertTrue(self.execute(directory)['ok'])
        before = (directory / 'journal.json').read_bytes()

        async def connected():
            params = StdioServerParameters(command=str(self.env / 'bin/python'), args=[
                '-m', 'hpc_mcp', '--config', str(self.config), '--state-dir', str(self.state),
                'serve', '--tool-profile', 'batch'], env=dict(os.environ,
                    PYTHONPATH=str(self.code / 'src'), HPC_MCP_CONTROL_DIR=str(self.control.root)))
            async with Client(params, mode='auto') as client:
                response = await client.call_tool('upgrade_report', {'transaction_dir': str(directory)})
                self.assertFalse(response.is_error, response.content)
                self.assertTrue(response.structured_content['client_reload_verified'], response)
                tools = {t.name: t for t in (await client.list_tools()).tools}
                self.assertTrue(tools['upgrade_report'].annotations.read_only_hint)

        asyncio.run(asyncio.wait_for(connected(), timeout=30))
        self.assertEqual((directory / 'journal.json').read_bytes(), before)


class HistoryWitnessTests(unittest.TestCase):
    def test_row_values_are_checked_and_additive_schema_is_allowed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE records(id TEXT, body TEXT, payload BLOB)')
                db.execute('INSERT INTO records VALUES (?,?,?)', ('a', 'original', b'blob'))
                db.commit()
            witness = database(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute('ALTER TABLE records ADD COLUMN extra TEXT')
                db.execute('CREATE TABLE new_schema(x TEXT)'); db.commit()
            self.assertEqual(database(path, witness), witness)
            with closing(sqlite3.connect(path)) as db:
                db.execute('UPDATE records SET body="changed"'); db.commit()
            with self.assertRaisesRegex(ValueError, 'rows changed'):
                database(path, witness)

    def test_removed_columns_or_database_cannot_pass(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE t(id TEXT, old TEXT)'); db.commit()
            witness = database(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute('ALTER TABLE t DROP COLUMN old'); db.commit()
            with self.assertRaises(ValueError):
                database(path, witness)
            path.unlink()
            with self.assertRaises(ValueError):
                database(path, witness)
