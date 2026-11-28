"""Pinned compatibility previews must not guess defaults or execute migration text."""

import base64
from contextlib import redirect_stdout
from copy import deepcopy
import json
import io
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from hpc_mcp.runtime_info import RuntimeIdentity
from hpc_mcp.tool_catalog import ADVANCED_TOOLS, DEFAULT_TOOL_PROFILE
from hpc_mcp.updates import API, REPOSITORY, UpdateService
from hpc_mcp.upgrade_metadata import (
    MAX_METADATA_BYTES, MAX_METADATA_RESPONSE_BYTES, METADATA_PATH, local_metadata,
    parse_metadata,
)
from test_update_http import Response, comparison, reference


class UpgradeMetadataTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.local = dict(version='0.1.0', kind='source', commit="a" * 40, dirty=False,
                          checkout=str(self.root / 'repo'), branch='main', origin=REPOSITORY,
                          python=sys.executable)
        install = patch('hpc_mcp.updates.installation', side_effect=lambda: deepcopy(self.local))
        install.start()
        self.addCleanup(install.stop)
        self.metadata = deepcopy(local_metadata()['metadata'])

    def service(self, configured=None, source='default', current_metadata=None):
        if current_metadata is None:
            runtime = RuntimeIdentity()
        else:
            with patch('hpc_mcp.upgrade_metadata.local_metadata', return_value={
                'status': 'available', 'metadata': current_metadata}):
                runtime = RuntimeIdentity()
        runtime.set_profile(configured, source=source)
        return UpdateService(self.root / 'state', runtime=runtime)

    def contents(self, metadata=None):
        raw = json.dumps(metadata or self.metadata).encode()
        return dict(type='file', path=METADATA_PATH, encoding='base64', size=len(raw),
                    content=base64.encodebytes(raw).decode())

    def http(self, metadata=None, contents=None):
        payload = contents if contents is not None else self.contents(metadata)
        return patch('hpc_mcp.updates.urllib.request.urlopen', side_effect=[
            Response(reference()), Response(comparison()),
            payload if isinstance(payload, Exception) else Response(payload)])

    def test_checked_in_metadata_matches_package_and_runtime_catalog(self):
        project_file = Path(__file__).resolve().parents[1] / 'pyproject.toml'
        pyproject = tomllib.loads(project_file.read_text())
        self.assertEqual(self.metadata['package_version'], pyproject['project']['version'])
        self.assertEqual(self.metadata['default_tool_profile'], DEFAULT_TOOL_PROFILE)
        self.assertEqual(set(self.metadata['advanced_only_tools']), ADVANCED_TOOLS)
        self.assertIn('upgrade_metadata.json',
                      pyproject['tool']['setuptools']['package-data']['hpc_mcp'])

    def test_target_is_pinned_and_default_changes_are_previewed(self):
        old = dict(self.metadata, default_tool_profile='advanced')
        # Model a previously installed release whose implicit startup default was advanced.
        with patch('hpc_mcp.runtime_info.DEFAULT_TOOL_PROFILE', 'advanced'):
            service = self.service(current_metadata=old)
        with self.http() as network:
            value = service.plan()
        self.assertTrue(value['ok'], value)
        migration = value['compatibility']
        self.assertIsNone(migration['configured_tool_profile'])
        self.assertEqual(migration['current_effective_tool_profile'], 'advanced')
        self.assertEqual(migration['target_effective_tool_profile'], 'batch')
        self.assertIn('job_submit', migration['newly_hidden_tools'])
        self.assertEqual(migration['recommended_entrypoints'],
                         ['batch_plan', 'batch_start', 'batch_advance', 'batch_status', 'batch_refresh'])
        request = network.call_args_list[-1].args[0]
        self.assertEqual(request.full_url, API + '/contents/' + METADATA_PATH + '?ref=' + 'b' * 40)
        self.assertEqual(migration['target_metadata']['target_commit'], 'b' * 40)
        self.assertEqual(value['commands'][1]['argv'][-1], 'b' * 40)
        self.assertFalse(migration['client_config_modified'])
        self.assertFalse(migration['task_data_migrated'])
        self.assertTrue(migration['client_reload_required'])
        self.assertFalse((self.root / 'state/history.sqlite3').exists())

    def test_explicit_override_is_preserved_without_automatic_advanced_selection(self):
        for profile in ('batch', 'advanced'):
            service = self.service(profile, source='argument')
            with self.subTest(profile=profile), self.http():
                value = service.plan(force=True)
            migration = value['compatibility']
            self.assertEqual(migration['configured_tool_profile'], profile)
            self.assertEqual(migration['current_profile_source'], 'argument')
            self.assertEqual(migration['target_effective_tool_profile'], profile)
            self.assertEqual(migration['target_startup_option'],
                             ['serve', '--tool-profile', profile])
        service = self.service()
        with self.http():
            value = service.plan(force=True, selected_tool_profile='advanced')
        self.assertEqual(value['compatibility']['target_effective_tool_profile'], 'advanced')
        self.assertEqual(value['compatibility']['hidden_tools'], [])
        self.assertEqual(service.runtime.profile['effective'], 'batch')

    def test_separate_cli_needs_reported_configuration_or_explicit_target(self):
        service = UpdateService(self.root / 'state')
        with self.http():
            value = service.plan()
        self.assertFalse(value['ok'])
        self.assertIsNone(value['compatibility']['target_effective_tool_profile'])
        self.assertEqual(value['compatibility']['current_profile_source'], 'unknown')
        self.assertEqual(value['commands'], [])
        with self.http():
            value = service.plan(force=True, configured_tool_profile='default')
        self.assertTrue(value['ok'])
        self.assertIsNone(value['compatibility']['configured_tool_profile'])
        self.assertEqual(value['compatibility']['target_effective_tool_profile'], 'batch')
        with self.http():
            value = service.plan(force=True, selected_tool_profile='advanced')
        self.assertTrue(value['ok'])
        self.assertEqual(value['compatibility']['target_effective_tool_profile'], 'advanced')

    def test_unknown_or_invalid_target_metadata_stops_commands(self):
        missing = HTTPError(API, 404, 'SECRET', {}, Response(b'SECRET'))
        cases = [missing, HTTPError(API, 503, 'SECRET', {}, Response(b'SECRET')),
                 HTTPError(API, 429, 'SECRET', {'Retry-After': '30'}, Response(b'SECRET')),
                 self.contents(dict(self.metadata, schema_version=99)),
                 self.contents(dict(self.metadata, default_tool_profile='invented')),
                 dict(self.contents(), content='not base64 SECRET'),
                 dict(self.contents(), size=MAX_METADATA_BYTES + 1),
                 dict(self.contents(), path='some/other/file'),
                 dict(self.contents(), type='symlink')]
        for payload in cases:
            with self.subTest(payload=str(payload)[:60]), self.http(contents=payload):
                value = self.service().plan(force=True)
            self.assertFalse(value['ok'])
            self.assertEqual(value['commands'], [])
            self.assertIsNone(value['compatibility']['target_effective_tool_profile'])
            self.assertIn('target_compatibility_unknown',
                          [b['error_code'] for b in value['blocker_details']])
            self.assertNotIn('SECRET', json.dumps(value))
            target = value['compatibility']['target_metadata']
            blocker = next(b for b in value['blocker_details']
                           if b['error_code'] == 'target_compatibility_unknown')
            self.assertEqual(blocker['retryable'], target['retryable'])

    def test_metadata_has_a_smaller_http_read_limit(self):
        response = Response(b'x' * (MAX_METADATA_RESPONSE_BYTES + 2048))
        with patch('hpc_mcp.updates.urllib.request.urlopen', side_effect=[
            Response(reference()), Response(comparison()), response]):
            value = self.service().plan()
        self.assertFalse(value['ok'])
        self.assertEqual(response.read_sizes, [MAX_METADATA_RESPONSE_BYTES + 1])
        self.assertEqual(value['compatibility']['target_metadata']['error_code'],
                         'upstream_response_too_large')

    def test_changed_disk_identity_requires_new_process_and_does_not_rewrite_startup(self):
        service = self.service()
        self.local['commit'] = 'c' * 40
        with patch('hpc_mcp.updates.urllib.request.urlopen', side_effect=[
            Response(reference()), Response(comparison(base='c' * 40)), Response(self.contents())]):
            value = service.plan()
        self.assertFalse(value['ok'])
        self.assertEqual(value['version']['process']['installation']['commit'], 'a' * 40)
        self.assertEqual(value['version']['disk']['commit'], 'c' * 40)
        self.assertIn('process_reload_required',
                      [b['error_code'] for b in value['blocker_details']])
        self.assertEqual(value['commands'], [])

    def test_declared_python_and_manual_requirements_block_but_full_tests_are_reported(self):
        for change, code in ((dict(minimum_python=[99, 0]), 'unsupported_python'),
                             (dict(manual_migration_required=True), 'manual_migration_required')):
            with self.subTest(change=change), self.http(dict(self.metadata, **change)):
                value = self.service().plan(force=True)
            self.assertFalse(value['ok'])
            self.assertIn(code, [b['error_code'] for b in value['blocker_details']])
            self.assertEqual(value['commands'], [])
        with self.http(dict(self.metadata, full_verification_required=True)):
            value = self.service().plan(force=True)
        self.assertTrue(value['ok'])
        self.assertTrue(value['compatibility']['full_verification_required'])

    def test_old_cache_cannot_supply_target_metadata_and_metadata_does_not_poison_check_cache(self):
        service = self.service()
        with self.http(contents=self.contents(dict(self.metadata, schema_version=99))):
            value = service.plan()
        cache = json.loads(service.cache.read_text())
        self.assertTrue(cache['ok'])
        self.assertNotIn('compatibility', cache)
        self.assertNotIn('version', cache)
        with patch('hpc_mcp.updates.urllib.request.urlopen',
                   return_value=Response(self.contents())) as network:
            value = service.plan()
        self.assertTrue(value['check']['cached'])
        self.assertTrue(value['ok'])
        self.assertEqual(network.call_count, 1)

    def test_declared_tools_and_requirements_are_strictly_validated(self):
        for change in (dict(schema_version=True), dict(advanced_only_tools=['job_submit', []]),
                       dict(supported_tool_profiles=['batch', 'batch']),
                       dict(minimum_python=[True, 11]), dict(full_verification_required='yes'),
                       dict(migration_notes=['line\ncontrol']),
                       dict(renamed_tools=[{'old': 'job_submit', 'new': 'job_submit'}]),
                       dict(recommended_calculation_tools=['arbitrary command;'])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_metadata(json.dumps(dict(self.metadata, **change)).encode())

    def test_declared_renames_are_data_only_and_catalog_does_not_change(self):
        metadata = dict(self.metadata, renamed_tools=[{'old': 'old_entry', 'new': 'new_entry'}])
        service = self.service()
        with self.http(metadata):
            value = service.plan()
        self.assertEqual(value['compatibility']['renamed_tools'], metadata['renamed_tools'])
        self.assertFalse(value['compatibility']['client_config_modified'])
        self.assertEqual(service.runtime.profile['effective'], 'batch')

    def test_cli_profile_options_produce_preview_without_loading_cluster_config(self):
        from hpc_mcp.cli import main
        config = self.root / 'invalid.toml'
        config.write_text('invalid = [')
        output = io.StringIO()
        args = ['hpc-mcp', '--config', str(config), '--state-dir', str(self.root / 'state'),
                'update-plan', '--configured-tool-profile', 'default',
                '--selected-tool-profile', 'advanced']
        with self.http(), patch.object(sys, 'argv', args), redirect_stdout(output):
            main()
        value = json.loads(output.getvalue())
        self.assertTrue(value['ok'])
        self.assertEqual(value['compatibility']['current_profile_source'], 'user_reported')
        self.assertEqual(value['compatibility']['target_effective_tool_profile'], 'advanced')
        self.assertEqual(value['version']['process']['installation']['commit'], 'a' * 40)
        self.assertFalse((self.root / 'state/history.sqlite3').exists())
        self.assertEqual(config.read_text(), 'invalid = [')

    def test_unsupported_explicit_profile_cannot_be_silently_replaced(self):
        metadata = dict(self.metadata, supported_tool_profiles=['batch'],
                        dynamic_prepare_tools_profile='batch')
        with self.http(metadata):
            value = self.service('advanced', source='argument').plan()
        self.assertFalse(value['ok'])
        self.assertEqual(value['commands'], [])
        self.assertEqual(value['compatibility']['status'], 'invalid')
        self.assertEqual(value['compatibility']['target_default_tool_profile'], 'batch')
        self.assertIsNone(value['compatibility']['target_effective_tool_profile'])
