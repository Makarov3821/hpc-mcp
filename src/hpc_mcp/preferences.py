"""Resolve one snapshot of user defaults for a new operation."""
from copy import deepcopy
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
import json
import re
import tomllib


GLOBAL_SECTIONS = {'server', 'runner', 'setup', 'history', 'display', 'accounting', 'inspection', 'updates', 'upgrade'}


def table(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be a TOML table')
    return value


def checked_limits(values):
    from .workflow import WorkflowLimits
    try:
        return asdict(WorkflowLimits(**values))
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


def defaults():
    from .call_defaults import RULES
    from .handler_runner import RunnerSettings
    from .scripts import Resources
    from .monitor import MonitorSettings
    return {
        'batch': {'limits': checked_limits({}), 'max_tasks_per_batch': 500,
                  'start_monitor': False, 'max_request_bytes': 1048576, 'max_plan_bytes': 4194304},
        'monitor': asdict(MonitorSettings()),
        **{section: {k: rule[0] for k, rule in fields.items()} for section, fields in RULES.items()},
        'scripts': {'resources': asdict(Resources()), 'script_name': 'hpc-mcp-job.sh',
                    'max_setup_steps': 128, 'modules_per_step': 32, 'container_runtime': 'apptainer',
                    'bind_read_only': True, 'scratch_variable': 'TMPDIR', 'scratch_cleanup': True},
        'runner': {k: v for k, v in asdict(RunnerSettings()).items() if k != 'mode'},
        'applications': {},
        'validation': {'max_log_bytes': 2097152, 'success_tail_chars': 8192},
    }


def resolve(data, cluster=None):
    """Return effective values and sources, preserving scope of application parameters."""
    from .monitor import settings_from
    result = defaults()
    sources = {}

    def merge(dest, patch, prefix, source):
        for key, value in table(patch, prefix).items():
            field = f'{prefix}.{key}' if prefix else key
            if prefix == 'applications':
                if not re.fullmatch(r'[a-z][a-z0-9_]{0,47}', key):
                    raise ValueError(f'invalid application name {field}')
                app = table(value, field)
                if set(app) != {'parameters'}:
                    raise ValueError(f'{field} requires a parameters table')
                params = table(app['parameters'], field + '.parameters')
                json.dumps(params, allow_nan=False)
                dest.setdefault(key, {'parameters': {}})['parameters'].update(deepcopy(params))
                for param in params:
                    sources[f'{field}.parameters.{param}'] = source
            elif key not in dest:
                raise ValueError(f'unknown configuration key {field}')
            elif isinstance(dest[key], dict) and field != 'monitor.input_cache_cleanup':
                merge(dest[key], value, field, source)
            else:
                dest[key] = value
                sources[field] = source

    merge(result, {k: v for k, v in data.items() if k != 'clusters'}, '', 'global')
    if cluster is not None:
        sections = table(table(data.get('clusters', {}), 'clusters').get(cluster, {}), f'clusters.{cluster}')
        misplaced = GLOBAL_SECTIONS.intersection(sections)
        if misplaced:
            raise ValueError(f'{sorted(misplaced)} belong at the top level, outside clusters.{cluster}')
        merge(result, {k: v for k, v in sections.items() if k in result}, '', f'clusters.{cluster}')
        if 'probe.timeout' not in sources and 'command_timeout' in sections:
            result['probe']['timeout'] = sections['command_timeout']
            sources['probe.timeout'] = f'clusters.{cluster}.command_timeout'
    batch = result['batch']
    checked_limits(batch['limits'])
    from .handler_runner import RunnerSettings
    from .call_defaults import validate
    from .scripts import Resources
    from .jobs import relative_path
    script = result['scripts']
    Resources(**script['resources'])
    if ('/' in relative_path(script['script_name']) or script['script_name'].startswith(('.hpc-mcp-', '.xn02-')) or
            script['container_runtime'] not in ('apptainer', 'singularity') or
            not isinstance(script['scratch_variable'], str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', script['scratch_variable']) or
            any(type(script[k]) is not bool for k in ('bind_read_only', 'scratch_cleanup')) or
            any(type(script[k]) is not int or script[k] < 1 for k in ('max_setup_steps', 'modules_per_step'))):
        raise ValueError('invalid scripts configuration')
    validate(result)
    RunnerSettings(**result['runner'])
    settings_from(result['monitor'])
    if type(batch['start_monitor']) is not bool:
        raise ValueError('batch.start_monitor must be boolean')
    if type(batch['max_tasks_per_batch']) is not int or not 1 <= batch['max_tasks_per_batch'] <= 500:
        raise ValueError('batch.max_tasks_per_batch must be 1..500')
    for section, keys in [('batch', ('max_request_bytes', 'max_plan_bytes')),
                          ('validation', ('max_log_bytes', 'success_tail_chars'))]:
        for key in keys:
            if type(result[section][key]) is not int or result[section][key] < 1:
                raise ValueError(f'{section}.{key} must be a positive integer')
    return result, sources


def contents(path, *, optional=False):
    if path is None:
        return b''
    try:
        return Path(path).expanduser().read_bytes()
    except FileNotFoundError:
        if optional:
            return b''
        raise


@lru_cache(maxsize=8)
def parsed(raw):
    return tomllib.loads(raw.decode('utf-8'))


@lru_cache(maxsize=32)
def resolved(raw, cluster):
    # Cache by the actual bytes. Atomic replacement and same-timestamp edits are visible.
    return resolve(parsed(raw), cluster)


def effective(path, cluster=None):
    try:
        return deepcopy(resolved(contents(path, optional=True), cluster))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f'{path}: {exc}') from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def upgrade_preferences(path):
    """Upgrade tools must also work on installations whose cluster config needs repair."""
    try:
        data = parsed(contents(path, optional=True))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        data = {}
    try:
        return resolve({key: data[key] for key in ('updates', 'upgrade') if key in data})
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def template():
    import tomlkit
    from .config import Cluster
    document = tomlkit.document()
    document.add(tomlkit.comment('HPC MCP user defaults. Explicit call arguments override individual fields.'))
    def present(value):
        if isinstance(value, dict):
            return {k: present(v) for k, v in value.items() if v is not None}
        return value
    descriptions = {
        'batch': 'New batches only. Per-batch limits override individual fields.',
        'monitor': 'New coordinator instances. input_cache_cleanup is optional; omit to disable.',
        'ssh': 'SSH and rsync connection settings. Intervals are seconds.',
        'sync': 'Grace period for a newly launched download worker, in seconds.',
        'planning': 'Preparation budgets for submission scripts and serialized plans, in bytes.',
        'applications': 'Use [clusters.lab.applications.<name>.parameters] for registered application defaults.',
        'runner': 'Host resource budgets. Execution permissions use the existing handler-runner configuration.',
        'scripts': 'Generated scripts only. Optional resources include queue, memory_mb, memory_scope and time_minutes.',
        'validation': 'Final application log budget in bytes; success marker search window in decoded characters.',
        'server': 'Tool profile is fixed when the MCP server starts.',
        'upgrade': 'Local upgrade budgets are pinned when creating an executable upgrade plan.',
    }
    for section, values in defaults().items():
        if section in descriptions:
            document.add(tomlkit.comment(descriptions[section]))
        document[section] = present(values)
    cluster = asdict(Cluster('lab', 'my-ssh-alias', 'lsf', '/shared/jobs'))
    del cluster['name']
    document['clusters'] = {'lab': {**cluster, 'applications': {'vasp': {'parameters': {
        'nodes': 4, 'cores_per_node': 28}}}}}
    return tomlkit.dumps(document)
