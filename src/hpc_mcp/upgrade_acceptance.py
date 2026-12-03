"""Stdlib upgrade acceptance driver; target code runs only on disposable copies."""

import json
from pathlib import Path
import time

from .upgrade_backup import copy_tree, estimate, manifest, preservation, size
from .upgrade_metadata import METADATA_PATH, parse_metadata
from .upgrade_support import UpgradeError, atomic, available_space, file_hash, git


def verify(runner, evidence, expected):
    plan = runner.plan
    mode = plan.get('verification', 'quick')
    directory = runner.root / ('verification-' + str(len(list(runner.root.glob('verification-*')))))
    directory.mkdir(mode=0o700)
    report_path = directory / 'report.json'
    report = {'schema_version': 1, 'verification': mode, 'expected_commit': expected,
              'started_at': time.time(), 'status': 'running', 'checks': [],
              'client_reload_verified': False,
              'cluster_read_only': {'status': 'skipped', 'reason': 'No cluster connection requested'},
              'real_computation': {'status': 'skipped', 'reason': 'Requires separate authorization'}}

    def save():
        atomic(report_path, report)
        runner.stage('verification_' + report['status'], verification_report=str(report_path),
                     verification_report_sha256=file_hash(report_path),
                     verification_status=report['status'])

    def check(name, callback):
        started = time.monotonic()
        item = {'name': name, 'status': 'running', 'required': True}
        report['checks'].append(item)
        save()
        previous_log = runner.value.get('last_log')
        try:
            result = callback() or {}
            item.update(status=result.get('status', 'passed'))
            if item['status'] not in ('passed', 'failed', 'skipped'):
                raise ValueError('Invalid verification result')
            item.update(result)
            if item['status'] == 'skipped':
                item['required'] = False
            if item['status'] == 'failed':
                raise UpgradeError('verification_failed', 'Upgrade acceptance failed: ' + name)
        except Exception:
            item.update(status='failed', reason='Inspect the private verification log')
            raise
        finally:
            item['seconds'] = round(time.monotonic() - started, 3)
            if runner.value.get('last_log') != previous_log:
                item['log'] = runner.value['last_log']
            save()

    def unchanged_source():
        if git(plan, 'rev-parse', 'HEAD') != expected or git(plan, 'status', '--porcelain',
                '--untracked-files=normal', '--', '.', ':!.hpc-mcp-upgrade.json',
                ':!.hpc-mcp-environment-*'):
            raise UpgradeError('verification_failed', 'Installed commit or worktree differs.')
        return {'commit': expected, 'clean': True}

    try:
        save()
        check('source_worktree', unchanged_source)
        check('dependencies', lambda: (runner.run(
            [plan['python']['path'], '-I', '-m', 'pip', 'check'], 'dependency_check') and {}))
        check('live_data_before', lambda: preservation(plan, evidence))
        metadata = parse_metadata((Path(plan['installation']) / METADATA_PATH).read_bytes())
        required = metadata.get('required_upgrade_checks', [])
        if (metadata['full_verification_required'] or 'full' in required) and mode != 'full':
            raise UpgradeError('full_verification_required', 'This target requires explicit full verification.')

        def snapshot():
            available_space(directory, estimate(plan) + size(plan['environment']),
                            64 * 1024 * 1024)
            checkout = directory / 'checkout'
            executable = plan['git']['path']
            prefix = [executable, '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']
            runner.run([*prefix, 'clone', '--no-hardlinks', '--no-checkout', '--',
                        plan['installation'], str(checkout)], 'verification_checkout')
            runner.run([*prefix, '-C', str(checkout), 'checkout', '--detach', expected],
                       'verification_target')
            runner.run([*prefix, '-C', str(checkout), 'remote', 'set-url', 'origin', plan['origin']],
                       'verification_origin')
            environment = directory / 'environment'
            copy_tree(plan['environment'], environment)
            states = []
            for index, entry in enumerate(evidence['states']):
                target = directory / f'state-{index}'
                if entry['exists']:
                    if manifest(entry['backup']) != entry['manifest']:
                        raise UpgradeError('backup_changed', 'State backup changed before compatibility checks.')
                    copy_tree(entry['backup'], target)
                    database = target / 'history.sqlite3'
                    if database.is_symlink():
                        raise UpgradeError('unsafe_history', 'History database cannot be a symlink.')
                    if entry.get('consistent_database'):
                        import shutil
                        shutil.copy2(entry['consistent_database'], database)
                        for suffix in ('-wal', '-shm', '-journal'):
                            database.with_name(database.name + suffix).unlink(missing_ok=True)
                    from .upgrade_probe import database as database_rows
                    database_rows(Path(entry['source']) / 'history.sqlite3', database_rows(database))
                else:
                    target.mkdir(mode=0o700)
                states.append(str(target))
            if not states:
                target = directory / 'empty-state'; target.mkdir(mode=0o700)
                states.append(str(target))
            configs = []
            for index, entry in enumerate(evidence['configs']):
                path = directory / f'config-{index}.toml'
                if entry['exists']:
                    if file_hash(entry['backup']) != entry['sha256']:
                        raise UpgradeError('backup_changed', 'Configuration backup changed before checks.')
                    import shutil
                    shutil.copy2(entry['backup'], path)
                configs.append(str(path))
            if not configs:
                configs = [str(directory / 'missing.toml')]
            launcher = directory / 'launch.py'
            launcher.write_text('import sys, runpy\n'
                f'sys.path.insert(0, {str(checkout / "src")!r})\n'
                'sys.dont_write_bytecode = True\n'
                'runpy.run_module("hpc_mcp", run_name="__main__")\n')
            launcher.chmod(0o600)
            request = {'checkout': str(checkout), 'expected': expected, 'states': states,
                       'configs': configs, 'tool_profile': plan['tool_profile'],
                       'launcher': str(launcher), 'workspace': str(directory),
                       'control_dir': str(directory / 'control'),
                       'proof': str(directory / 'history-proof.json'), 'required_checks': required}
            atomic(directory / 'request.json', request)
            return {'disposable_installation': True, 'states': len(states),
                    'original_state_initialized': False}

        check('disposable_snapshot', snapshot)

        def probe(step):
            output = runner.run([str(directory / 'environment/bin/python'), '-I',
                str(Path(__file__).with_name('upgrade_probe.py')), str(directory / 'request.json'),
                step], 'probe_' + step, timeout=plan.get('budgets', {}).get('probe_seconds', 120))
            return json.loads(output.strip().splitlines()[-1])

        check('cli', lambda: probe('cli'))
        check('configuration_history_bindings', lambda: probe('history'))
        check('official_sdk', lambda: probe('sdk'))
        check('handler_runner', lambda: probe('handler_runner'))
        check('history_rows_preserved', lambda: probe('history_preserved'))
        if mode == 'full':
            def full():
                checkout = directory / 'checkout'
                if not any((checkout / 'tests').glob('test_*.py')):
                    raise UpgradeError('full_tests_missing', 'Target does not contain its regression suite.')
                script = directory / 'full.py'
                script.write_text('import os, sys, unittest\n'
                    f'os.chdir({str(checkout)!r})\n'
                    f'sys.path.insert(0, {str(checkout / "src")!r})\n'
                    'for key in list(os.environ):\n'
                    '    if key.startswith("HPC_MCP_"): os.environ.pop(key)\n'
                    f'os.environ["HPC_MCP_CONTROL_DIR"] = {str(directory / "full-control")!r}\n'
                    'os.environ["PYTHONDONTWRITEBYTECODE"] = "1"\n'
                    f'os.environ["PYTHONPATH"] = {str(checkout / "src")!r}\n'
                    'suite=unittest.defaultTestLoader.discover("tests")\n'
                    'result=unittest.TextTestRunner(verbosity=2).run(suite)\n'
                    'import json\nfrom pathlib import Path\n'
                    f'Path({str(directory / "full-result.json")!r}).write_text(json.dumps({{\n'
                    '"tests_run":result.testsRun,"failures":len(result.failures),\n'
                    '"errors":len(result.errors),"skipped":len(result.skipped),\n'
                    '"skipped_tests":[str(t) for t,_ in result.skipped][:100]}))\n'
                    'sys.exit(0)\n')
                runner.run([str(directory / 'environment/bin/python'), '-I', str(script)],
                           'full_regression', timeout=plan.get('budgets', {}).get('regression_seconds', 1800))
                counts = json.loads((directory / 'full-result.json').read_text())
                return {'suite': 'unittest discover -s tests', 'disposable_installation': True,
                        **counts, 'status': 'passed' if counts['tests_run'] and not
                            (counts['failures'] or counts['errors']) else 'failed'}
            check('full_regression', full)
        else:
            report['checks'].append({'name': 'full_regression', 'status': 'skipped',
                'required': False, 'seconds': 0, 'reason': 'quick selected; full requires explicit selection'})
        check('live_data_after', lambda: preservation(plan, evidence))
        check('source_after', unchanged_source)
        report['status'] = 'passed'
    except Exception as error:
        report['status'] = 'failed'
        report['failure'] = getattr(error, 'code', 'verification_failed')
        raise UpgradeError(report['failure'], 'Upgrade acceptance failed; inspect the verification report.') from error
    finally:
        report['finished_at'] = time.time()
        report['seconds'] = round(report['finished_at'] - report['started_at'], 3)
        save()
    return report
