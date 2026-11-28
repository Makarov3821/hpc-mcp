"""Real official SDK stdio lifecycle and dynamic handler discovery, without SSH."""
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
try:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
except ImportError:
    Client = None

ROOT = Path(__file__).resolve().parents[1]

def local_scheduler_environment(fixture):
    ssh = fixture.bin / 'ssh'
    ssh.write_text('#!/usr/bin/env python3\nimport os,sys\n'
        "os.execvp('bash',['bash','-c',' '.join(sys.argv[sys.argv.index('alias')+1:])])\n")
    ssh.chmod(0o755)
    return dict(os.environ, PYTHONPATH=str(ROOT / 'src'), PATH=str(fixture.bin) + ':' + os.environ['PATH'])


@unittest.skipIf(Client is None, 'install mcp extra for real stdio integration')
class StdioIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_version_identity_disk_change_and_profile_reconnect_in_both_modes(self):
        from hpc_mcp.history import History, now
        for mode in ('auto', 'legacy'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / 'repo'
                repo.mkdir()
                shutil.copytree(ROOT / 'src', repo / 'src',
                                ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
                shutil.copyfile(ROOT / 'pyproject.toml', repo / 'pyproject.toml')
                (repo / '.gitignore').write_text('__pycache__/\n*.pyc\n*.egg-info/\n')
                def git(*args):
                    return subprocess.run(['git', '-C', str(repo), *args],
                        capture_output=True, text=True, check=True).stdout.strip()
                git('init', '--initial-branch=main')
                git('remote', 'add', 'origin', 'https://github.com/Makarov3821/hpc-mcp.git')
                git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    'commit', '-m', 'Initial temporary test source')
                before = git('rev-parse', 'HEAD')
                state = root / 'state'
                history = History(state)
                run = {'run_id': 'r_' + 'a' * 32, 'created_at': now(),
                       'phase': 'prepared', 'state': 'unknown'}
                history.add(run)
                args = ['-m', 'hpc_mcp', '--config', str(root / 'missing.toml'),
                        '--state-dir', str(state), 'serve']
                def parameters(profile=None):
                    return StdioServerParameters(command=sys.executable,
                        args=args + (['--tool-profile', profile] if profile else []),
                        env=dict(os.environ, PYTHONPATH=str(repo / 'src')), cwd=str(root))
                async def call(client, name, arguments=None):
                    result = await client.call_tool(name, arguments or {})
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content
                async with Client(parameters(), mode=mode) as client:
                    initial = await call(client, 'server_version')
                    self.assertEqual(initial['process']['installation']['commit'], before)
                    self.assertIs(initial['reload_required'], False)
                    self.assertIn('+g' + before[:7], client.server_info.version)
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    self.assertTrue(tools['server_version'].annotations.read_only_hint)
                    self.assertFalse(tools['server_version'].annotations.open_world_hint)
                    settings = await call(client, 'settings_get')
                    self.assertEqual(settings['tool_catalog']['profile_source'], 'default')
                    self.assertIsNone(settings['tool_catalog']['configured_profile'])
                    # Advance only the temporary checkout while this MCP process stays alive.
                    (repo / 'upgrade-marker.txt').write_text('Synthetic disk revision\n')
                    git('add', 'upgrade-marker.txt')
                    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-m', 'Advance temporary disk revision')
                    after = git('rev-parse', 'HEAD')
                    changed = await call(client, 'server_version')
                    self.assertTrue(changed['reload_required'])
                    self.assertEqual(changed['process']['installation']['commit'], before)
                    self.assertEqual(changed['disk']['commit'], after)
                    self.assertEqual((await call(client, 'job_get', {'run_id': run['run_id']}))['run'], run)
                for profile in ('batch', 'advanced'):
                    async with Client(parameters(profile), mode=mode) as client:
                        value = await call(client, 'server_version')
                        self.assertEqual(value['process']['installation']['commit'], after)
                        self.assertIs(value['reload_required'], False)
                        settings = await call(client, 'settings_get')
                        self.assertEqual(settings['tool_catalog']['profile_source'], 'argument')
                        self.assertEqual(settings['tool_catalog']['configured_profile'], profile)
                        tools = {tool.name for tool in (await client.list_tools()).tools}
                        self.assertEqual('job_prepare' in tools, profile == 'advanced')
                        self.assertIn('batch_plan', tools)
                        self.assertEqual((await call(client, 'job_get', {'run_id': run['run_id']}))['run'], run)

    async def test_batch_tools_annotations_and_durable_start_in_both_modes(self):
        for mode in ('auto', 'legacy'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                import test_jobs
                fixture = test_jobs.JobLifecycleTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                project = root / 'project'
                tasks = []
                for name in ('B', 'D'):
                    task_dir = project / name
                    task_dir.mkdir(parents=True)
                    (task_dir / 'job.sh').write_text("#!/bin/bash\nprintf 'result' > result.txt\n")
                    tasks.append({'task_id': name, 'input_dir': str(task_dir),
                        'script': 'job.sh', 'outputs': ['result.txt'], 'input_files': ['job.sh']})
                params = StdioServerParameters(command=sys.executable,
                    args=['-m', 'hpc_mcp', '--config', str(root / 'clusters.toml'),
                          '--state-dir', str(root / 'state'), 'serve'],
                    env=local_scheduler_environment(fixture), cwd=str(root))
                async def call(client, name, args):
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.is_error, response.content)
                    return response.structured_content
                async with Client(params, mode=mode) as client:
                    tools = {t.name: t for t in (await client.list_tools()).tools}
                    for name in ('plan', 'start', 'advance', 'refresh', 'status', 'pause', 'resume', 'review'):
                        self.assertIn('batch_' + name, tools)
                    from hpc_mcp.tool_catalog import ADVANCED_TOOLS
                    self.assertTrue(ADVANCED_TOOLS.isdisjoint(tools))
                    for name in ('setup_flow_create', 'application_get', 'cluster_probe',
                                 'job_get', 'job_cancel', 'job_logs', 'job_status', 'job_sync_preview', 'job_sync_start', 'monitor_stop',
                                 'local_cache_cleanup', 'cluster_work_cleanup', 'retention_hold',
                                 'retention_release', 'retention_status', 'retention_finalize', 'cluster_registry_probe',
                                 'cluster_registry_reconcile'):
                        self.assertIn(name, tools)
                    catalog = (await call(client, 'settings_get', {}))['tool_catalog']
                    self.assertEqual(catalog['profile'], 'batch')
                    self.assertFalse(catalog['advanced_enabled'])
                    cleanup = await call(client, 'local_cache_cleanup', {})
                    self.assertTrue(cleanup['dry_run'])
                    self.assertEqual(cleanup['candidate_count'], 0)
                    rejected = await call(client, 'local_cache_cleanup', {
                        'dry_run': False, 'review_token': cleanup['review_token']})
                    self.assertFalse(rejected['ok'])
                    applied = await call(client, 'local_cache_cleanup', {
                        'dry_run': False, 'review_token': cleanup['review_token'],
                        'confirmation_note': 'Synthetic approval of exact empty cache preview'})
                    self.assertTrue(applied['ok'])
                    self.assertTrue(tools['local_cache_cleanup'].annotations.destructive_hint)
                    remote = await call(client, 'cluster_work_cleanup', {})
                    self.assertFalse(remote['ok'])  # Explicit configured cluster required.
                    unavailable = await client.call_tool('job_prepare', {})
                    self.assertTrue(unavailable.is_error)
                    self.assertTrue(tools['batch_status'].annotations.read_only_hint)
                    self.assertFalse(tools['batch_plan'].annotations.read_only_hint)
                    self.assertTrue(tools['batch_start'].annotations.open_world_hint)
                    await call(client, 'cluster_configure', {'cluster': 'lab', 'settings': {
                        'ssh_host': 'alias', 'scheduler': 'lsf', 'work_root': str(fixture.remote)}})
                    value = await call(client, 'batch_plan', {'request_key': 'stdio-batch',
                        'name': 'Two tasks', 'cluster': 'lab', 'project_root': str(project),
                        'tasks': tasks, 'compact': False})
                    self.assertTrue(value['ok'], value)
                    self.assertEqual(len(value['plan']['workflow_plan']['runs']), 2)
                    rejected = await call(client, 'batch_start', {'batch_id': value['batch_id'],
                        'review_token': 'wrong', 'confirmation_note': 'Synthetic approval'})
                    self.assertEqual(rejected['error'], 'batch_token_invalid')
                    started = await call(client, 'batch_start', {'batch_id': value['batch_id'],
                        'review_token': value['review_token'], 'confirmation_note': 'Synthetic complete approval'})
                    self.assertEqual(started['stage'], 'running')
                async with Client(params, mode=mode) as client:
                    status = await call(client, 'batch_status', {'batch_id': value['batch_id']})
                    self.assertEqual(status['confirmed_submissions'], 1)
                    submitted = next(t for t in status['tasks'] if t['job_id'])
                    args = {'run_id': submitted['run_id']}
                    preview = await call(client, 'job_sync_preview', args)
                    self.assertEqual([f['path'] for f in preview['files']], ['result.txt'])
                    download = await call(client, 'job_sync_start', args)
                    self.assertTrue(download['ok'], download)
                    operation_id = download['operation']['operation_id']
                    for task in status['tasks']:
                        run = await call(client, 'job_get', {'run_id': task['run_id']})
                        self.assertEqual(run['run']['phase'], 'submitted' if task['job_id'] else 'prepared')
                async with Client(params, mode=mode) as client:
                    for _ in range(100):
                        operation = (await call(client, 'job_sync_operation',
                            {'operation_id': operation_id}))['operation']
                        if operation['state'] not in ('queued', 'running'):
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(operation['state'], 'succeeded', operation)
                    self.assertEqual((project / submitted['task_id'] / 'result.txt').read_text(), 'result')
                    await call(client, 'batch_pause', {'batch_id': value['batch_id']})
                    paused = await call(client, 'batch_status', {'batch_id': value['batch_id']})
                    self.assertEqual(paused['counts'], {'paused': 2})

    async def test_shared_retention_release_and_cleanup_over_real_stdio(self):
        import test_jobs
        from hpc_mcp.config import ConfigManager
        for mode in ('auto', 'legacy'):
            fixture = test_jobs.JobLifecycleTests()
            fixture.setUp()
            try:
                run = fixture.prepare()
                rid = run['run_id']
                self.assertTrue(test_jobs.authorized_submit(fixture.jobs, rid)['ok'])
                self.assertTrue(test_jobs.authorized_sync(fixture.jobs, rid)['ok'])
                for path in Path(run['remote_dir']).rglob('*'):
                    os.utime(path, (1, 1))
                os.utime(run['remote_dir'], (1, 1))
                ssh = fixture.bin / 'ssh'
                ssh.write_text('#!/usr/bin/env python3\nimport os,sys\n'
                    "os.execvp('bash',['bash','-c',' '.join(sys.argv[sys.argv.index('alias')+1:])])\n")
                ssh.chmod(0o755)
                config = fixture.root / 'clusters.toml'
                ConfigManager(config, {}).set('lsf', {'ssh_host': 'alias', 'scheduler': 'lsf',
                                                       'work_root': str(fixture.remote)})
                params = StdioServerParameters(command=sys.executable,
                    args=['-m', 'hpc_mcp', '--config', str(config), '--state-dir', str(fixture.state), 'serve'],
                    env=dict(os.environ, PYTHONPATH=str(ROOT / 'src'),
                             PATH=str(fixture.bin) + ':' + os.environ['PATH']), cwd=str(fixture.root))
                async def call(client, name, args):
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.is_error, response.content)
                    return response.structured_content
                async with Client(params, mode=mode) as client:
                    status = await call(client, 'cluster_registry_probe', {'cluster': 'lsf'})
                    self.assertFalse(status['node_conflict'])
                    await call(client, 'retention_hold', {'cluster': 'lsf', 'run_ids': [rid],
                        'holder': 'another-agent', 'reason': 'Synthetic second stage'})
                    for holder in ('submission', 'another-agent'):
                        plan = await call(client, 'retention_release', {'cluster': 'lsf',
                            'run_ids': [rid], 'holder': holder, 'reason': 'Synthetic stage finished'})
                        result = await call(client, 'retention_release', {'dry_run': False,
                            'review_token': plan['review_token'], 'confirmation_note': 'Synthetic exact approval'})
                        self.assertTrue(result['ok'], result)
                        if holder == 'submission':
                            status = await call(client, 'retention_status', {'cluster': 'lsf', 'run_ids': [rid]})
                            self.assertFalse(status['tasks'][0]['cleanup_allowed'])
                    plan = await call(client, 'cluster_work_cleanup', {'cluster': 'lsf', 'older_than_seconds': 0})
                    self.assertEqual(plan['candidate_count'], 1, plan)
                    result = await call(client, 'cluster_work_cleanup', {'dry_run': False,
                        'review_token': plan['review_token'], 'confirmation_note': 'Synthetic exact cleanup approval'})
                    self.assertTrue(result['ok'], result)
                self.assertFalse(Path(run['remote_dir']).exists())
                async with Client(params, mode=mode) as client:
                    status = await call(client, 'retention_status', {'cluster': 'lsf', 'run_ids': [rid]})
                    self.assertEqual(status['tasks'][0]['state'], 'deleted')
            finally:
                fixture.doCleanups()

    async def test_approved_automatic_completion_over_real_stdio(self):
        import test_finalization
        from hpc_mcp.config import ConfigManager
        for mode in ('auto', 'legacy'):
            fixture = test_finalization.FinalizationTests()
            fixture.setUp()
            try:
                root = fixture.fixture.root
                config = root / 'clusters.toml'
                ConfigManager(config, {}).set('lsf', {'ssh_host': 'alias', 'scheduler': 'lsf',
                    'work_root': str(fixture.fixture.remote)})
                fixture.jobs.config_path = config
                run = fixture.synced()
                rid = run['run_id']
                ssh = fixture.fixture.bin / 'ssh'
                ssh.write_text('#!/usr/bin/env python3\nimport os,sys\n'
                    "os.execvp('bash',['bash','-c',' '.join(sys.argv[sys.argv.index('alias')+1:])])\n")
                ssh.chmod(0o755)
                params = StdioServerParameters(command=sys.executable,
                    args=['-m', 'hpc_mcp', '--config', str(config), '--state-dir',
                          str(fixture.jobs.history.root), 'serve'], cwd=str(root),
                    env=dict(os.environ, PYTHONPATH=str(ROOT / 'src'),
                             PATH=str(fixture.fixture.bin) + ':' + os.environ['PATH']))
                async def call(client, name, args):
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.is_error, response.content)
                    return response.structured_content
                async with Client(params, mode=mode) as client:
                    tools = {t.name: t for t in (await client.list_tools()).tools}
                    self.assertTrue(tools['retention_finalize'].annotations.destructive_hint)
                    result = await call(client, 'retention_finalize', {'run_ids': [rid]})
                    self.assertTrue(result['tasks'][0]['cleanup_ready'], result)
                    self.assertEqual(result['tasks'][0]['application']['status'], 'unverified')
                    again = await call(client, 'retention_finalize', {'run_ids': [rid]})
                    self.assertEqual(again['tasks'][0]['retention_revision'], result['tasks'][0]['retention_revision'])
                async with Client(params, mode=mode) as client:
                    status = await call(client, 'retention_status', {'cluster': 'lsf', 'run_ids': [rid]})
                    self.assertTrue(status['tasks'][0]['cleanup_ready'])
                    await call(client, 'retention_hold', {'cluster': 'lsf', 'run_ids': [rid],
                        'holder': 'submission', 'reason': 'Synthetic explicit preservation'})
                    result = await call(client, 'retention_finalize', {'run_ids': [rid]})
                    self.assertFalse(result['tasks'][0]['cleanup_ready'])
                    self.assertIn('explicit_hold_requires_manual_release', result['tasks'][0]['blockers'])
            finally:
                fixture.doCleanups()

    async def test_registered_single_input_uses_batch_and_advanced_tools_require_explicit_profile(self):
        import test_applications
        from hpc_mcp.config import ConfigManager
        from hpc_mcp.history import History
        for mode in ('auto', 'legacy'):
            fixture = test_applications.ApplicationTests()
            fixture.setUp()
            try:
                fixture.register()
                root = fixture.fixture.root
                config = root / 'clusters.toml'
                ConfigManager(config, {}).set('lsf', {'ssh_host': 'alias', 'scheduler': 'lsf',
                    'work_root': str(fixture.fixture.remote)})
                base_args = ['-m', 'hpc_mcp', '--config', str(config),
                    '--state-dir', str(fixture.jobs.history.root), 'serve']
                params = StdioServerParameters(command=sys.executable, args=base_args,
                    env=local_scheduler_environment(fixture.fixture), cwd=str(root))
                async def call(client, name, args):
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.is_error, response.content)
                    return response.structured_content
                async with Client(params, mode=mode) as client:
                    tools = {t.name for t in (await client.list_tools()).tools}
                    self.assertNotIn('gaussian_prepare', tools)
                    self.assertNotIn('application_prepare', tools)
                    details = await call(client, 'application_get', {'application': 'gaussian'})
                    self.assertIn('cpus', details['application']['manifest']['parameters']['properties'])
                    value = await call(client, 'batch_plan', {'request_key': 'one-card',
                        'name': 'Single input', 'cluster': 'lsf', 'project_root': str(root),
                        'tasks': [{'application': 'gaussian', 'input_path': str(fixture.card)}],
                        'start_monitor': False})
                    self.assertTrue(value['ok'], value)
                    self.assertEqual(len(value['tasks']), 1)
                    started = await call(client, 'batch_start', {'batch_id': value['batch_id'],
                        'review_token': value['review_token'], 'confirmation_note': 'Synthetic one-input approval'})
                    self.assertEqual(started['task_count'], 1)
                    forbidden = await client.call_tool('job_submit', {'run_id': value['tasks'][0]['run_id']})
                    self.assertTrue(forbidden.is_error)
                advanced = StdioServerParameters(command=sys.executable,
                    args=base_args + ['--tool-profile', 'advanced'],
                    env=local_scheduler_environment(fixture.fixture), cwd=str(root))
                async with Client(advanced, mode=mode) as client:
                    tools = {t.name for t in (await client.list_tools()).tools}
                    self.assertIn('gaussian_prepare', tools)
                    self.assertIn('application_prepare', tools)
                    self.assertIn('job_submit', tools)
                    self.assertIn('batch_start', tools)
                    catalog = (await call(client, 'settings_get', {}))['tool_catalog']
                    self.assertEqual(catalog['profile'], 'advanced')
                    denied = await client.call_tool('job_submit', {'run_id': value['tasks'][0]['run_id']})
                    self.assertTrue(denied.is_error)  # Workflow ownership still guards submission.
                history = History(fixture.jobs.history.root)
                self.assertEqual(history.get(value['tasks'][0]['run_id'])['phase'], 'submitted')
                self.assertEqual((root / 'submissions').read_text(), '1')
            finally:
                fixture.doCleanups()

    async def test_discovery_tools_and_restart_in_modern_and_legacy_modes(self):
        for mode in ('auto', 'legacy'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root=Path(directory); config=root/'clusters.toml'; state=root/'state'; project=root/'project'
                project.mkdir(); (project/'water.gjf').write_text('# hf/sto-3g\n\nwater\n\n0 1\nH 0 0 0\n\n')
                params=StdioServerParameters(command=sys.executable,args=['-m','hpc_mcp','--config',str(config),'--state-dir',str(state),'serve','--tool-profile','advanced'],
                    env=dict(os.environ,PYTHONPATH=str(ROOT/'src')),cwd=str(root))
                async def call(client,name,args={}):
                    result=await client.call_tool(name,args)
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content
                async with asyncio.timeout(45):
                    async with Client(params,mode=mode) as client:
                        self.assertEqual(client.server_info.name,'hpc-mcp')
                        tools={t.name:t for t in (await client.list_tools()).tools}
                        self.assertNotIn('gaussian_prepare',tools)
                        self.assertNotIn('profile_plan',tools)
                        self.assertNotIn('application_check',tools)
                        self.assertIn('application_review_request',tools)
                        self.assertIn('application_prepare',tools)
                        self.assertIn('job_sync',tools)
                        self.assertIn('job_submission_plan',tools)
                        self.assertIn('job_authorize',tools)
                        for name in ('start', 'get', 'list', 'pause', 'resume', 'tick'):
                            self.assertIn('job_lifecycle_' + name, tools)
                        self.assertIn('workflow_review',tools)
                        self.assertIn('workflow_plan',tools)
                        self.assertIn('setup_flow_create',tools)
                        self.assertIn('setup_flow_cleanup',tools)
                        self.assertIn('setup_flow_step',tools)
                        self.assertIn('setup_flow_confirm',tools)
                        self.assertIn('handler_runner_status',tools)
                        self.assertIn('handler_runner_configure',tools)
                        runner=await call(client,'handler_runner_status',{'probe':True})
                        self.assertTrue(runner['available'],runner.get('diagnostic'))
                        self.assertEqual(runner['settings']['mode'],'isolated')
                        denied=await call(client,'handler_runner_configure',{'settings':{'mode':'trusted'},'confirmation_note':''})
                        self.assertFalse(denied['ok'])
                        self.assertEqual((await call(client,'application_list'))['applications'],[])
                        missing=await call(client,'application_prepare',{'application':'gaussian','cluster':'lab','input_path':str(project/'water.gjf'),'project_root':str(project)})
                        self.assertEqual(missing['error'],'application_not_registered')
                        await call(client,'cluster_configure',{'cluster':'lab','settings':{'ssh_host':'lab','scheduler':'lsf','work_root':'/tmp/hpc-mcp-example'}})
                        flow=(await call(client,'setup_flow_create',{'kind':'application_adaptation','request_key':'gaussian-first','label':'gaussian'}))['flow']
                        workspace=Path(flow['workspace']);self.assertTrue(workspace.is_relative_to(state/'onboarding'))
                        blocked_cleanup=await call(client,'setup_flow_cleanup',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],'dry_run':False})
                        self.assertEqual(blocked_cleanup['error'],'setup_flow_in_use')
                        flow=(await call(client,'setup_flow_step',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],'action':'application_source',
                            'payload':{'application':'gaussian','source_paths':[str(ROOT/'examples/applications/gaussian/original/qg16')]}}))['flow']
                        shutil.copytree(ROOT/'examples/applications/gaussian',workspace/'bundle')
                        blocked_install=await call(client,'application_install',{'bundle_dir':str(workspace/'bundle')})
                        self.assertEqual(blocked_install['error'],'application_setup_flow_required')
                        flow=(await call(client,'setup_flow_step',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],'action':'application_install','payload':{'bundle_dir':str(workspace/'bundle')}}))['flow']
                        token=flow['business']['review_token']
                        blocked=await call(client,'application_activate',{'application':'gaussian','version':1,'review_token':token,'confirmation_note':'Confirmed but not reviewed.'})
                        self.assertFalse(blocked['ok'])
                        flow=(await call(client,'setup_flow_step',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],'action':'application_review_request','payload':{'author_session':'test-author'}}))['flow']
                        packet=flow['business']['review_request']
                        report={'reviewer_session':'test-independent-reviewer','fresh_context':True,'verdict':'pass',
                                'checks':{k:'Synthetic test evidence.' for k in packet['required_checks']},
                                'differences':[],'unresolved':[],'allowed_changes':[]}
                        flow=(await call(client,'setup_flow_step',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],'action':'application_review_submit','payload':{'report':report}}))['flow']
                        bypass=await call(client,'application_activate',{'application':'gaussian','version':1,'review_token':token,'confirmation_note':'confirmed'})
                        self.assertEqual(bypass['error'],'application_setup_flow_required')
                        closed=(await call(client,'setup_flow_confirm',{'flow_id':flow['flow_id'],'expected_revision':flow['revision'],
                            'confirmation_token':flow['business']['confirmation_token'],'confirmation_note':'User confirmed exact generator and supported scope.'}))['flow']
                        self.assertEqual(closed['state'],'completed')
                        preview=await call(client,'setup_flow_cleanup',{'flow_id':flow['flow_id'],'expected_revision':closed['revision']})
                        self.assertTrue(preview['dry_run']);self.assertTrue(workspace.exists())
                        cleaned=await call(client,'setup_flow_cleanup',{'flow_id':flow['flow_id'],'expected_revision':closed['revision'],'dry_run':False})
                        self.assertEqual(cleaned['flow']['state'],'cleaned');self.assertFalse(workspace.exists())
                        prepared=await call(client,'application_prepare',{'application':'gaussian','cluster':'lab','input_path':str(project/'water.gjf'),'project_root':str(project)})
                        run_id=prepared['run']['run_id']
                        lifecycle=await call(client,'job_lifecycle_get',{'run_id':run_id})
                        self.assertEqual(lifecycle['lifecycle']['stage'],'awaiting_authorization')
                        self.assertEqual(lifecycle['application_result']['status'],'unverified')
                        denied=await call(client,'job_lifecycle_start',{'run_id':run_id})
                        self.assertEqual(denied['error'],'submission_authorization_required')
                        self.assertEqual(prepared['run']['phase'],'prepared')
                        self.assertEqual(prepared['plugin']['version'],1)
                        details=await call(client,'job_get',{'run_id':run_id})
                        self.assertIn('#BSUB -n 28',details['run']['generated_script'])
                        denied=await call(client,'job_submit',{'run_id':run_id})
                        self.assertEqual(denied['error'],'submission_authorization_required')
                        plan=await call(client,'job_submission_plan',{'run_id':run_id})
                        self.assertEqual(plan['plan']['manifest'],details['run']['manifest'])
                        bad=await call(client,'job_authorize',{'run_id':run_id,'review_token':'wrong','confirmation_note':'Synthetic user approval'})
                        self.assertEqual(bad['error'],'submission_authorization_invalid')
                        approved=await call(client,'job_authorize',{'run_id':run_id,'review_token':plan['review_token'],'confirmation_note':'Synthetic exact-plan approval; do not submit'})
                        self.assertTrue(approved['ok'])
                        self.assertEqual((await call(client,'job_get',{'run_id':run_id}))['run']['phase'],'prepared')

                    async with Client(params,mode=mode) as client:
                        tools={t.name:t for t in (await client.list_tools()).tools}
                        restored=await call(client,'setup_flow_get',{'flow_id':flow['flow_id']})
                        self.assertEqual(restored['flow']['state'],'cleaned')
                        self.assertEqual(restored['flow']['artifacts'][0]['application'],'gaussian')
                        self.assertIn('gaussian_prepare',tools)
                        self.assertIn('parameters',tools['gaussian_prepare'].input_schema['properties'])
                        model_schema=json.dumps(tools['gaussian_prepare'].input_schema)
                        self.assertIn('local_scratch',model_schema)
                        self.assertIn('cpus',model_schema)
                        prepared=await call(client,'gaussian_prepare',{'cluster':'lab','input_path':str(project/'water.gjf'),'project_root':str(project),'parameters':{'cpus':24}})
                        self.assertEqual(prepared['resources']['cpus'],24)
                        old=await call(client,'job_get',{'run_id':run_id})
                        self.assertEqual(old['run']['template']['application_plugin']['version'],1)
                        blocked=await call(client,'application_remove',{'application':'gaussian','dry_run':False})
                        self.assertEqual(blocked['error'],'application_in_use')
                        await call(client,'job_cancel',{'run_id':run_id})
                        await call(client,'job_cancel',{'run_id':prepared['run']['run_id']})
                        removed=await call(client,'application_remove',{'application':'gaussian','dry_run':False})
                        self.assertEqual(removed['residual_paths'],[])
                    async with Client(params,mode=mode) as client:
                        tools={t.name:t for t in (await client.list_tools()).tools}
                        self.assertNotIn('gaussian_prepare',tools)
                        self.assertEqual((await call(client,'application_list'))['applications'],[])
