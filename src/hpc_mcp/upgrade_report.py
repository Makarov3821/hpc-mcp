"""Read durable acceptance evidence and observe this MCP connection's actual reload."""

from pathlib import Path

from .upgrade_support import UpgradeError, file_hash, private_read, validate_plan


def report(directory, runtime=None, state=None, config=None):
    root = Path(directory).expanduser().resolve()
    value = private_read(root / 'journal.json')
    plan = validate_plan(value['envelope'])
    verification = None
    if value.get('verification_report'):
        path = Path(value['verification_report'])
        if not path.resolve().is_relative_to(root) or path.is_symlink() \
                or file_hash(path) != value.get('verification_report_sha256'):
            raise UpgradeError('report_changed', 'Verification evidence changed; inspect the private transaction.')
        verification = private_read(path)
    expected = (plan['source_commit'] if value.get('outcome') == 'rolled_back'
                or value.get('operation') == 'rollback'
                else plan['target_commit'])
    if verification is not None and verification.get('expected_commit') != expected:
        raise UpgradeError('report_changed', 'Acceptance evidence refers to a different commit.')
    reload = {'verified': False, 'scope': 'this_connection_only',
              'reason': 'Read this report through the reconnected MCP service'}
    if runtime is not None:
        observed = runtime.describe()
        startup = observed['process']['installation']
        guard = observed['installation_control']
        matches = {
            'transaction_complete': value.get('complete') is True,
            'installation_verified': verification is not None and verification['status'] == 'passed',
            'source': startup.get('checkout') == plan['installation'],
            'startup_commit': startup.get('commit') == expected,
            'clean_identity': observed['reload_required'] is False,
            'guard': guard.get('enforced') is True,
            'environment': guard.get('environment') == plan['environment'],
            'state': str(Path(state).resolve()) in plan['states'] if state else False,
            'config': str(Path(config).resolve()) in {c['path'] for c in plan['configs']}
                if config else not plan['configs'],
            'tool_profile': observed['process']['tool_profile']['effective'] == plan['tool_profile'],
        }
        reload.update(verified=all(matches.values()), checks=matches,
                      pid=observed['process']['pid'], started_at=observed['process']['started_at'],
                      reason='Observed current protected MCP startup; other clients are not attested')
    return {'ok': True, 'transaction': value['transaction'], 'stage': value['stage'],
            'outcome': value.get('outcome'), 'expected_commit': expected,
            'installation_complete': value.get('installation_complete', False),
            'verification': verification, 'client_reload': reload,
            'client_reload_verified': reload['verified'], 'task_state_restored': False,
            'journal': str(root / 'journal.json')}
