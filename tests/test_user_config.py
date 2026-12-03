"""Single-file defaults, overrides, replay and public entry points."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from hpc_mcp.applications import ApplicationService

from hpc_mcp.config import ConfigManager, load_config
from hpc_mcp.handler_runner import HandlerRunner
from hpc_mcp.installation_guard import default_config_name
from hpc_mcp.preferences import effective, template
from hpc_mcp.scripts import script_generate
from test_stdio import Client, ROOT
if Client is not None:
    from mcp.client.stdio import StdioServerParameters


class UserConfigTests(unittest.TestCase):
    def test_template_roundtrip_and_edit_preserves_user_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.toml'
            path.write_text('# my cluster\n' + template())
            manager = ConfigManager(path, load_config(path))
            manager.set('lab', {'command_timeout': 44})
            self.assertIn('# my cluster', path.read_text())
            policy, _ = effective(path, 'lab')
            self.assertEqual(policy['applications']['vasp']['parameters']['nodes'], 4)
            self.assertEqual(load_config(path)['lab'].command_timeout, 44)

    def test_precedence_invalid_values_and_legacy_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'clusters.toml').touch()
            self.assertEqual(default_config_name(root), 'clusters.toml')
            path = root / 'config.toml'
            base = '[clusters.lab]\nssh_host="login"\nscheduler="slurm"\nwork_root="/jobs"\n'
            path.write_text(base + 'command_timeout=42\n[batch.limits]\nmax_in_flight=88\nsubmissions_per_minute=20\n'
                            '[clusters.lab.batch.limits]\nmax_in_flight=12\n'
                            '[clusters.lab.scripts.resources]\nqueue="big"\n')
            self.assertEqual(default_config_name(root), 'config.toml')
            self.assertEqual(effective(path, 'lab')[0]['batch']['limits']['submissions_per_minute'], 20)
            self.assertEqual(effective(path, 'lab')[0]['probe']['timeout'], 42)
            self.assertIn('#SBATCH --partition=big', script_generate('slurm', {'command':['true']}, path, 'lab')['script'])
            for bad in ('[batch.limits]\nmax_in_flight=true', '[monitor]\ntypo=3',
                        '[runner]\nmode="trusted"', '[probe]\nunknown=3'):
                path.write_text(base + bad)
                with self.assertRaisesRegex(ValueError, 'config.toml'):
                    load_config(path)

    def test_validation_uses_frozen_budget_and_detects_markers_across_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / 'final.log'
            service = Mock()
            service.locked.side_effect = nullcontext
            rules = {'log': log.name, 'failure_marker': 'FAILED', 'success_marker': 'DONE'}
            service.record.return_value = ({'manifest': {'validation': rules}}, root)
            plugin = {'application': 'test', 'version': 'v1', 'request': {'input_name': 'input'},
                      'parameters': {}, 'cluster_settings': {}}
            item = {'path': log.name}
            service.jobs.history.get.return_value = {
                'template': {'application_plugin': plugin}, 'state': 'succeeded',
                'sync_state': 'complete', 'output_dir': str(root), 'output_manifest': [item]}

            def put(data):
                log.write_bytes(data)
                item['sha256'] = hashlib.sha256(data).hexdigest()

            put(b'x' * (2 * 1024**2) + b'DONE')
            with self.assertRaisesRegex(ValueError, 'max_log_bytes'):
                ApplicationService.validate(service, 'test', local_only=True)
            plugin['validation_budget'] = {'max_log_bytes': 3 * 1024**2, 'success_tail_chars': 4}
            self.assertEqual(ApplicationService.validate(service, 'test', local_only=True)['status'], 'passed')
            put(b'x' * 65534 + b'FAILED' + b'x' * 100 + b'DONE')
            self.assertEqual(ApplicationService.validate(service, 'test', local_only=True)['status'], 'failed')

    def test_declared_input_selection_applies_before_snapshot_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / 'source'
            src.mkdir()
            (src / 'INCAR').write_text('test')
            (src / 'WAVECAR').write_bytes(bytes(3000))
            HandlerRunner._copy(src, root / 'snapshot', 4, max_entries=2, selected={'INCAR'})
            self.assertEqual([p.name for p in (root / 'snapshot').iterdir()], ['INCAR'])


@unittest.skipIf(Client is None, 'MCP SDK required')
class HotReloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_and_cli_share_config_across_live_edits_and_exact_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.toml'
            base = ('[clusters.lab]\nssh_host="login"\nscheduler="lsf"\nwork_root="/jobs"\n'
                    '[batch.limits]\nsubmissions_per_minute=20\nmax_submissions_per_tick=20\n'
                    'poll_interval_seconds=30\n[clusters.lab.batch.limits]\nmax_in_flight=')
            config.write_text(base + '88\n')
            taskdir = root / 'task'
            taskdir.mkdir()
            (taskdir / 'job.sh').write_text('#!/bin/bash\ntrue\n')
            tasks = [{'input_dir': str(taskdir), 'script': 'job.sh', 'outputs': ['result']}]
            request = dict(name='Example', cluster='lab', project_root=str(root), tasks=tasks)
            argv = ['-m', 'hpc_mcp', '--config', str(config), '--state-dir', str(root/'state')]
            env = dict(os.environ, PYTHONPATH=str(ROOT/'src'), HPC_MCP_CONTROL_DIR=str(root/'control'))
            params = StdioServerParameters(command=sys.executable, args=argv + ['serve'], env=env)
            async with Client(params) as client:
                async def call(tool, **args):
                    result = await client.call_tool(tool, args)
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content

                original = await call('batch_plan', request_key='a', **request)
                self.assertEqual(original['limits']['max_in_flight'], 88)
                self.assertTrue(original['ok'])
                config.write_text(base + '12\n[display]\ncompact=false\n')
                current = await call('settings_get', cluster='lab')
                self.assertEqual(current['batch']['limits']['max_in_flight'], 12)
                self.assertEqual(current['sources']['batch.limits.max_in_flight'], 'clusters.lab')
                replay = await call('batch_plan', request_key='a', **request)
                self.assertEqual(replay['review_token'], original['review_token'])
                self.assertEqual(replay['limits']['max_in_flight'], 88)
                fresh = await call('batch_plan', request_key='fresh', **request)
                self.assertEqual(fresh['limits']['max_in_flight'], 12)
                override = await call('batch_plan', request_key='b', limits={'max_in_flight': 6}, **request)
                self.assertEqual(override['limits']['max_in_flight'], 6)
                self.assertEqual(override['limits']['submissions_per_minute'], 20)
                self.assertIn('plan', override)
                (root / 'tasks.json').write_text(json.dumps(tasks))
                cmd = [sys.executable, *argv, 'batch-plan', 'c', 'CLI', 'lab', '--project-root',
                       str(root), '--tasks-file', str(root/'tasks.json')]
                cli = json.loads(subprocess.check_output(cmd, env=env, cwd=root, text=True))
                self.assertEqual(cli['limits']['max_in_flight'], 12)
                self.assertEqual(cli['limits']['poll_interval_seconds'], 30)
