"""Version diagnostics must describe startup observations without claiming disk parity."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from hpc_mcp.runtime_info import RuntimeIdentity
from hpc_mcp.updates import REPOSITORY, installation


def source():
    return dict(version="0.1.0", kind="source", commit="a" * 40, dirty=False,
                checkout="/installation/repo", branch="main", origin=REPOSITORY,
                python=sys.executable)


class RuntimeInfoTests(unittest.TestCase):
    def identity(self, snapshot=None):
        with patch('hpc_mcp.updates.installation', return_value=snapshot or source()):
            return RuntimeIdentity()

    def test_same_version_number_different_disk_commit_requires_reload(self):
        identity = self.identity()
        disk = dict(source(), commit="b" * 40)
        value = identity.describe(disk)
        self.assertTrue(value['reload_required'])
        self.assertIn('commit_changed', value['reload_reasons'])
        self.assertEqual(value['process']['installation']['commit'], "a" * 40)
        self.assertEqual(value['disk']['commit'], "b" * 40)
        self.assertIn('aaaaaaa', value['display'])
        self.assertIn('bbbbbbb', value['disk_display'])
        self.assertFalse(value['installation_lock_enforced'])

    def test_matching_clean_identity_and_dirty_ambiguity(self):
        self.assertIs(self.identity().describe(source())['reload_required'], False)
        dirty = dict(source(), dirty=True)
        value = self.identity(dirty).describe(dirty)
        self.assertIsNone(value['reload_required'])
        self.assertIn('dirty', value['display'])
        self.assertIn('startup_observation', value['identity_scope'])
        value = self.identity().describe(dirty)
        self.assertTrue(value['reload_required'])
        self.assertIn('worktree_changed', value['reload_reasons'])

    def test_unknown_package_identity_is_honest(self):
        package = dict(version='0.1.0', kind='package', checkout=None, python=sys.executable)
        value = self.identity(package).describe(package)
        self.assertIsNone(value['reload_required'])
        self.assertIn('commit unknown', value['display'])
        self.assertIn('worktree unknown', value['display'])

    def test_snapshots_and_profile_configuration_cannot_be_rewritten_by_callers(self):
        original = source()
        identity = self.identity(original)
        original['commit'] = "b" * 40
        identity.startup['commit'] = "c" * 40
        identity.set_profile()
        self.assertEqual(identity.profile,
                         dict(configured=None, effective='batch', source='default'))
        identity.profile['effective'] = 'advanced'
        self.assertEqual(identity.profile['effective'], 'batch')
        self.assertEqual(identity.startup['commit'], "a" * 40)
        with self.assertRaises(ValueError):
            identity.set_profile('advanced', source='argument')
        with self.assertRaises(ValueError):
            self.identity().set_profile('')
        explicit = self.identity()
        explicit.set_profile('batch', source='argument')
        self.assertEqual(explicit.profile['configured'], 'batch')
        self.assertEqual(explicit.profile['source'], 'argument')

    def test_cli_version_needs_no_configuration_state_or_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'invalid.toml'
            config.write_text('invalid = [')
            state = root / 'state'
            base = [sys.executable, '-m', 'hpc_mcp', '--config', str(config),
                    '--state-dir', str(state)]
            value = json.loads(subprocess.run(base + ['version', '--json'],
                capture_output=True, text=True, check=True).stdout)
            self.assertTrue(value['ok'])
            self.assertEqual(value['process']['installation']['commit'], installation()['commit'])
            self.assertEqual(value['process']['tool_profile']['source'], 'not_applicable')
            display = subprocess.run(base + ['--version'], capture_output=True,
                                     text=True, check=True).stdout
            self.assertTrue(display.startswith(
                'hpc-mcp ' + value['process']['installation']['version'] + ' ('), display)
            self.assertFalse(state.exists())

    def test_source_version_survives_missing_git(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'pyproject.toml').write_text('[project]\nversion = "0.2.0"\n')
            module = root / 'src/hpc_mcp/updates.py'
            errors = (FileNotFoundError(), UnicodeDecodeError('utf8', b'\xff', 0, 1, 'invalid'))
            for error in errors:
                with self.subTest(error=type(error).__name__), \
                        patch('hpc_mcp.updates.__file__', str(module)), \
                        patch('hpc_mcp.updates._git', side_effect=error), \
                        patch('hpc_mcp.updates.importlib.metadata.distribution',
                              return_value=Mock(version='0.1.0', read_text=lambda _: '[]')):
                    value = installation()
                self.assertEqual(value['kind'], 'source')
                self.assertEqual(value['version'], '0.2.0')
                self.assertEqual(value['checkout'], str(root))
                self.assertIsNone(value['commit'])
                self.assertIsNone(value['dirty'])
                self.assertEqual(value['git_status'], 'unavailable')

    def test_packaged_vcs_commit_and_malformed_optional_metadata(self):
        for direct in ('[]', '{"vcs_info": [], "dir_info": []}', '{bad'):
            with self.subTest(direct=direct), tempfile.TemporaryDirectory() as directory, \
                    patch('hpc_mcp.updates.__file__', str(Path(directory) / 'pkg/updates.py')), \
                    patch('hpc_mcp.updates.importlib.metadata.distribution',
                          return_value=Mock(version='0.1.0', read_text=lambda _: direct)):
                value = installation()
                self.assertEqual(value['kind'], 'package')
                self.assertEqual(value['version'], '0.1.0')
        direct = json.dumps(dict(url=REPOSITORY + '.git',
                                vcs_info=dict(vcs='git', commit_id="a" * 40)))
        with tempfile.TemporaryDirectory() as directory, \
                patch('hpc_mcp.updates.__file__', str(Path(directory) / 'pkg/updates.py')), \
                patch('hpc_mcp.updates.importlib.metadata.distribution',
                      return_value=Mock(version='0.1.0', read_text=lambda _: direct)):
            self.assertEqual(installation()['commit'], "a" * 40)

    def test_unrecognized_origin_is_not_echoed(self):
        with patch('hpc_mcp.updates._git', side_effect=["a" * 40, 'main', '',
                   'https://user:SECRET@example.com/fork.git']):
            value = installation()
        self.assertEqual(value['origin_status'], 'unrecognized')
        self.assertIsNone(value['origin'])
        self.assertNotIn('SECRET', json.dumps(value))
