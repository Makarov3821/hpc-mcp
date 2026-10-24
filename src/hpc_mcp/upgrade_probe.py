"""Fixed diagnostics on disposable installation/state copies; never submit a job."""

import asyncio
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


def database(path, previous=None):
    """Hash complete original column values, allowing additive schema initialization only."""
    def quoted(name):
        return '"' + name.replace('"', '""') + '"'

    if not path.exists():
        if previous:
            raise ValueError('Original history database disappeared')
        return {}
    result = {}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('History integrity check failed')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                          "AND name NOT LIKE 'sqlite_%'")}
        if previous and set(previous) - tables:
            raise ValueError('Existing history tables disappeared')
        for table in sorted(tables if previous is None else previous):
            columns = [r[1] for r in db.execute('PRAGMA table_info(' + quoted(table) + ')')]
            selected = previous[table]['columns'] if previous is not None else columns
            if not set(selected) <= set(columns):
                raise ValueError('Existing history columns disappeared')
            fields = ','.join(quoted(c) for c in selected)
            checksum = hashlib.sha256()
            count = 0
            for row in db.execute('SELECT ' + fields + ' FROM ' + quoted(table) +
                                  ' ORDER BY ' + fields):
                raw = json.dumps(row, ensure_ascii=True, allow_nan=False,
                    default=lambda v: {'blob': v.hex()}).encode()
                checksum.update(len(raw).to_bytes(8, 'big')); checksum.update(raw)
                count += 1
            result[table] = {'columns': selected, 'rows': count, 'sha256': checksum.hexdigest()}
    if previous is not None and result != previous:
        raise ValueError('Existing history rows changed during compatibility checks')
    return result


def launch(payload, config, state, *arguments):
    return [sys.executable, '-I', payload['launcher'], '--config', config,
            '--state-dir', state, *arguments]


def cli(payload):
    config = payload['configs'][0]
    state = payload['states'][0]
    subprocess.run(launch(payload, config, state, '--help'), check=True,
                   capture_output=True, timeout=20)
    raw = subprocess.run(launch(payload, config, state, 'version', '--json'), check=True,
                         capture_output=True, text=True, timeout=20)
    value = json.loads(raw.stdout)
    identity(value, payload)
    return {'help': True, 'startup_commit': value['process']['installation']['commit']}


def identity(value, payload):
    observed = value['process']['installation']
    if observed['commit'] != payload['expected'] or observed['dirty'] is not False \
            or observed['checkout'] != payload['checkout'] or value['reload_required'] is not False \
            or value['installation_lock_enforced'] is not True:
        raise ValueError('Fresh protected process does not match the fixed installation')


def history(payload):
    from hpc_mcp.applications import ApplicationService, digest
    from hpc_mcp.config import load_config
    from hpc_mcp.jobs import JobService

    configurations = [load_config(c) if Path(c).exists() else {} for c in payload['configs']]
    witnesses, selected, active, dynamic = [], [], 0, []
    for state in payload['states']:
        before = database(Path(state) / 'history.sqlite3')
        # All service initialization writes go to the disposable state, never the original.
        jobs = JobService({}, state)
        apps = ApplicationService(jobs)
        index = apps.read_index()
        candidates = set(range(len(configurations)))
        dynamic.append(sorted(name + '_prepare' for name, entry in index.items()
                              if entry.get('active') and not entry.get('removing')))
        for name, entry in index.items():
            versions = set(entry.get('bindings', {}).values())
            if entry.get('active') is not None:
                versions.add(entry['active'])
            for version in versions:
                record, _ = apps.record(name, version)
                apps.validate_manifest(record['manifest'])
                dependencies = apps.runner.dependencies(record['manifest'])
                # Copies relocate site packages; compare content and runtime, not their root prefix.
                def content(values):
                    return {k: {f: v for f, v in item.items() if f != 'origin'}
                            for k, item in values.items()}
                if content(dependencies) != content(record.get('runner_dependencies', {})):
                    raise ValueError('Registered application dependency content changed')
                bound = {c for c, v in entry.get('bindings', {}).items() if v == version}
                for cluster in bound:
                    candidates &= {i for i, config in enumerate(configurations)
                        if cluster in config and config[cluster].scheduler == record['manifest']['scheduler']
                        and digest(asdict(config[cluster])) == record['cluster_settings'].get(cluster)}
                active += 1
        if not candidates:
            raise ValueError('No approved configuration preserves the registered application bindings')
        config = payload['configs'][min(candidates)]
        selected.append(config)
        # Decode every stored run using the public API; do not follow saved task paths.
        with jobs.history.connect() as db:
            for (run_id,) in db.execute('SELECT run_id FROM runs'):
                run = jobs.history.get(run_id)
                if run.get('run_id') != run_id:
                    raise ValueError('Historical run identity is incompatible')
        database(Path(state) / 'history.sqlite3', before)
        witnesses.append(before)
    proof = {'witnesses': witnesses, 'selected_configs': selected, 'active_versions': active,
             'dynamic_tools': dynamic}
    Path(payload['proof']).write_text(json.dumps(proof))
    Path(payload['proof']).chmod(0o600)
    return {'states': len(witnesses), 'active_versions': active,
            'existing_rows_preserved': True, 'schema_additions_allowed': True}


async def sdk(payload):
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from hpc_mcp.upgrade_metadata import local_metadata

    metadata = local_metadata()['metadata']
    proof = json.loads(Path(payload['proof']).read_text())
    sessions = 0
    for config, state, dynamic in zip(proof['selected_configs'], payload['states'], proof['dynamic_tools']):
        for mode in ('auto', 'legacy'):
            params = StdioServerParameters(command=sys.executable,
                args=launch(payload, config, state, 'serve',
                            '--tool-profile', payload['tool_profile'])[1:],
                env=dict(os.environ), cwd=payload['workspace'])
            async with Client(params, mode=mode) as client:
                async def call(name, arguments=None):
                    response = await client.call_tool(name, arguments or {})
                    if response.is_error:
                        raise ValueError('Read-only protocol diagnostic failed: ' + name)
                    return response.structured_content
                value = await call('server_version')
                identity(value, payload)
                if '+g' + payload['expected'][:7] not in client.server_info.version:
                    raise ValueError('Handshake version differs from startup identity')
                settings = await call('settings_get')
                if settings['tool_catalog']['profile'] != payload['tool_profile'] \
                        or settings['config_path'] != config or settings['state_dir'] != state:
                    raise ValueError('Configuration, state or tool mode changed')
                tools = {t.name for t in (await client.list_tools()).tools}
                required = set(metadata['recommended_calculation_tools']) | {'job_get', 'server_version'}
                if not required <= tools:
                    raise ValueError('Recommended protocol entrypoints are missing')
                advanced = set(metadata['advanced_only_tools'])
                if payload['tool_profile'] == 'batch' and advanced & tools \
                        or payload['tool_profile'] == 'advanced' and not advanced <= tools:
                    raise ValueError('Tool catalog differs from the selected mode')
                if (payload['tool_profile'] == 'batch' and set(dynamic) & tools) or \
                        (payload['tool_profile'] == 'advanced' and not set(dynamic) <= tools):
                    raise ValueError('Dynamic handler discovery differs from the selected mode')
                with closing(sqlite3.connect(Path(state) / 'history.sqlite3')) as db:
                    row = db.execute('SELECT run_id,data FROM runs ORDER BY run_id LIMIT 1').fetchone()
                if row and (await call('job_get', {'run_id': row[0]}))['run'] != json.loads(row[1]):
                    raise ValueError('Protocol history result changed')
                await call('application_list')
                sessions += 1
    return {'sessions': sessions, 'modes': ['auto', 'legacy'],
            'profile': payload['tool_profile'], 'protected_startup': True}


def runner(payload):
    from hpc_mcp.handler_runner import HandlerRunner
    proof = json.loads(Path(payload['proof']).read_text())
    required = 'handler_runner' in payload['required_checks']
    if not proof['active_versions'] and not required:
        return {'status': 'skipped', 'reason': 'No active application requires handler execution'}
    isolated, trusted = 0, 0
    for state in payload['states']:
        executor = HandlerRunner(state)
        if executor.settings().mode == 'isolated':
            if executor.describe(probe=True)['available'] is not True:
                raise ValueError('Required isolated handler runner is unavailable')
            isolated += 1
        elif required:
            raise ValueError('Target requires isolation; existing trusted configuration was retained')
        else:
            trusted += 1
    return {'isolated_probes': isolated, 'existing_trusted_states': trusted,
            'handler_code_executed': False}


def preserved(payload):
    proof = json.loads(Path(payload['proof']).read_text())
    for state, before in zip(payload['states'], proof['witnesses']):
        database(Path(state) / 'history.sqlite3', before)
    return {'all_original_rows_preserved': True, 'live_database_initialized': False}


def main():
    payload = json.loads(Path(sys.argv[1]).read_text())
    sys.path.insert(0, str(Path(payload['checkout']) / 'src'))
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['HPC_MCP_CONTROL_DIR'] = payload['control_dir']
    try:
        steps = {'cli': cli, 'history': history, 'sdk': lambda p: asyncio.run(sdk(p)),
                 'handler_runner': runner, 'history_preserved': preserved}
        result = {'status': 'passed', 'detail': steps[sys.argv[2]](payload)}
        if result['detail'].get('status') == 'skipped':
            result = result['detail']
    except Exception:
        # Detailed exceptions stay in the private command log, never in the public report.
        import traceback
        traceback.print_exc(file=sys.stderr)
        result = {'status': 'failed', 'reason': 'Probe failed; inspect the private stage log'}
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
