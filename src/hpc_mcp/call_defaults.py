"""Public call defaults shared by MCP and the CLI, with explicit field scopes."""
from .upgrade_support import UPGRADE_BUDGETS

# Each rule specifies a default and its supported range or choices.
RULES = {
    'upgrade': UPGRADE_BUDGETS,
    'ssh': {'connection_attempts': (1, 1, 100), 'server_alive_interval': (5, 0, 86400),
            'server_alive_count_max': (2, 1, 1000)},
    'sync': {'worker_start_grace_seconds': (30, 1, 86400)},
    'planning': {'script_bytes': (1048576, 1, 2**31), 'run_plan_bytes': (4194304, 1, 2**31),
                 'workflow_plan_bytes': (4194304, 1, 2**31), 'dependency_edges': (1000, 0, 100000),
                 'files_per_edge': (64, 1, 100000)},
    'finalization': {'output_patterns': (256, 1, 10000), 'max_min_matches': (50000, 1, 10000000)},
    'setup': {'source_files': (32, 1, 8192), 'source_bytes': (2097152, 1, 2**30),
              'plugin_files': (128, 1, 8192), 'plugin_bytes': (2097152, 1, 2**30),
              'cluster_bindings': (32, 1, 8192), 'dependencies': (32, 0, 8192)},
    'retention': {'max_run_ids': (500, 1, 10000), 'holders_per_task': (1000, 1, 100000),
                  'plan_ttl_seconds': (3600, 1, 604800)},
    'display': {
        'page_size': (50, 1, 500), 'event_page_size': (100, 1, 500),
        'event_detail_chars': (16384, 1, 16384), 'log_lines': (100, 1, 1000),
        'log_stream': ('stdout', ('stdout', 'stderr')), 'compact': (True,),
        'include_completed': (False,),
    },
    'maintenance': {
        'max_tree_entries': (50000, 1, 1000000), 'plan_ttl_seconds': (3600, 1, 604800),
        'plan_bytes': (4194304, 1, 2**31), 'older_than_seconds': (604800, 0, 10**9), 'page_size': (100, 1, 500),
        'cache_age_seconds': (86400, 0, 10**9), 'input_cache_bytes': (10 * 1024**3, 0, 2**60),
    },
    'history': {'telemetry_events_per_run': (1000, 1, 1000000), 'archive_bytes': (16777216, 1024, 2**31),
                'event_summary_bytes': (65536, 256, 2**28), 'event_page_bytes': (1048576, 1024, 2**30),
                'archive_age_seconds': (86400, 0, 10**9), 'archive_events': (1000, 1, 1000)},
    'accounting': {'refresh': (True,), 'page_size': (500, 1, 5000)},
    'probe': {'max_paths': (64, 0, 10000), 'module_avail': (True,), 'queue_details': (False,), 'max_module_bytes': (32768, 1024, 262144),
              'timeout': (30, 1, 300), 'max_probe_age_seconds': (3600, 30, 86400)},
    'inspection': {'python_nodes': (20000, 1, 1000000), 'report_entries': (256, 1, 100000),
                   'script_bytes': (262144, 1, 1048576), 'gaussian_card_bytes': (4194304, 1, 2**31),
                   'gaussian_marker_bytes': (1048576, 1024, 16 * 1024**2)},
    'updates': {'max_age_seconds': (86400, 0, 604800), 'timeout': (10, 1, 60),
                'verification': ('quick', ('quick', 'full'))},
    'server': {'tool_profile': ('batch', ('batch', 'advanced'))},
}


def validate(values):
    for section, fields in RULES.items():
        for field, rule in fields.items():
            value = values[section][field]
            valid = type(value) is type(rule[0])
            if valid and len(rule) == 3:
                valid = rule[1] <= value <= rule[2]
            elif valid and len(rule) == 2:
                valid = value in rule[1]
            if not valid:
                raise ValueError(f'invalid {section}.{field}: {value!r}, expected {rule}')


CALLS = {
    name: {'limit': 'display.page_size'} for name in (
        'batch_status', 'job_lifecycle_list', 'setup_flow_list', 'workflow_status', 'profile_list',
        'monitor_status', 'monitor_notifications', 'template_list', 'job_list', 'history_archives')
}
for name in ('batch_plan', 'batch_review', 'application_prepare', 'profile_list'):
    CALLS.setdefault(name, {})['compact'] = 'display.compact'
CALLS['batch_status']['include_completed'] = 'display.include_completed'
for name in ('local_cache_cleanup', 'cluster_work_cleanup'):
    CALLS[name] = {'older_than_seconds': 'maintenance.older_than_seconds', 'limit': 'maintenance.page_size'}
for name in ('job_storage_cleanup', 'job_cache_cleanup', 'application_cleanup', 'input_cache_cleanup'):
    CALLS[name] = {'older_than_seconds': 'maintenance.cache_age_seconds'}
CALLS['input_cache_cleanup']['max_cache_bytes'] = 'maintenance.input_cache_bytes'
for name in ('setup_flow_events', 'history_events'):
    CALLS[name] = {'limit': 'display.event_page_size'}
CALLS.update({
    'job_get': {'event_limit': 'display.event_page_size'},
    'history_event_detail': {'limit': 'display.event_detail_chars'},
    'job_logs': {'lines': 'display.log_lines', 'stream': 'display.log_stream'},
    'history_archive': {'limit': 'history.archive_events', 'older_than_seconds': 'history.archive_age_seconds'},
    'job_usage': {'refresh': 'accounting.refresh'}, 'usage_report': {'limit': 'accounting.page_size'},
    'cluster_probe': {k: 'probe.' + k for k in ('module_avail', 'max_module_bytes', 'timeout', 'queue_details')},
    'script_inspect': {'max_bytes': 'inspection.script_bytes'},
    'gaussian_result': {'max_bytes': 'inspection.gaussian_marker_bytes'},
    'update_check': {k: 'updates.' + k for k in ('max_age_seconds', 'timeout')},
    'update_plan': {k: 'updates.' + k for k in ('max_age_seconds', 'timeout', 'verification')},
})
CLI_NAMES = {'get': 'job_get', 'gaussian-prepare': 'application_prepare', 'history': 'job_list', 'logs': 'job_logs', 'lifecycle-list': 'job_lifecycle_list',
             'cache-cleanup': 'job_cache_cleanup', 'storage-cleanup': 'job_storage_cleanup'}


def apply(name, arguments, config_path):
    from .preferences import effective, upgrade_preferences
    omitted = {arg: key for arg, key in CALLS.get(name, {}).items() if arguments.get(arg) is None}
    if omitted:
        if name in ('update_plan', 'update_check'):
            values, _ = upgrade_preferences(config_path)
        else:
            values, _ = effective(config_path, arguments.get('cluster'))
        for arg, key in omitted.items():
            section, field = key.split('.')
            arguments[arg] = values[section][field]
