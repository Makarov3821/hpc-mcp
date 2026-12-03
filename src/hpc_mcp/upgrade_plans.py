"""Freeze machine and compatibility bindings for the standalone executor."""

from pathlib import Path
import shutil
import sys

from .installation_guard import InstallationControl
from .upgrade_support import RECOVERY_PROTOCOL, UpgradeError, config_snapshot, digest, fingerprint, preflight


def execution_plan(local, target, migration, state, config, guard, verification='quick'):
    try:
        if not guard.get('enforced') or guard.get('draining'):
            raise UpgradeError('guard_required', 'Generate executable plans through a protected entrypoint.')
        metadata = target.get('metadata', {})
        full = (metadata.get('full_verification_required') or
                'full' in metadata.get('required_upgrade_checks', []))
        if full and verification != 'full':
            raise UpgradeError('full_verification_required', 'Target requires an explicitly selected full verification plan.')
        if metadata.get('installation_control_protocol') != 1 \
                or metadata.get('upgrade_recovery_protocol') != RECOVERY_PROTOCOL:
            raise UpgradeError('target_protocol_unknown', 'Target lacks compatible usage and durable recovery protocols.')
        if local['checkout'] != guard.get('installation'):
            raise UpgradeError('guard_scope_changed', 'Observed source and protected installation differ.')
        environment = guard.get('environment', str(Path(sys.prefix).resolve()))
        control = InstallationControl(local['checkout'], environment, root=guard['control_dir'])
        scope = control.status()['scope']
        states = sorted(set(scope['states'] + [str(Path(state).resolve())]))
        configs = sorted(set(scope['configs'] + ([str(Path(config).resolve())] if config else [])))
        plan = {'schema_version': 1, 'installation': local['checkout'],
                'environment': environment, 'control_dir': guard['control_dir'],
                'source_commit': local['commit'], 'target_commit': target['target_commit'],
                'target_metadata_sha256': target['sha256'], 'origin': local['origin'], 'branch': 'main',
                'python': fingerprint(local['python']), 'git': fingerprint(shutil.which('git')),
                'states': states, 'configs': config_snapshot(configs),
                'tool_profile': migration['target_effective_tool_profile'],
                'minimum_python': metadata['minimum_python'],
                'full_verification_required': bool(full), 'verification': verification}
        from .preferences import upgrade_preferences
        settings, sources = upgrade_preferences(config)
        if any(key.startswith('upgrade.') for key in sources):
            plan['budgets'] = settings['upgrade']
        preflight(plan)
        return {'available': True, 'plan': plan, 'review_token': digest(plan),
                'requires_confirmation': True,
                'default_backup_root': str(Path(local['checkout']).parent / 'backups')}
    except (UpgradeError, OSError, ValueError, TypeError) as error:
        return {'available': False, 'error': getattr(error, 'code', 'execution_plan_unavailable'),
                'message': str(error) if isinstance(error, UpgradeError)
                else 'Cannot bind this installation to a standalone upgrade plan.'}
