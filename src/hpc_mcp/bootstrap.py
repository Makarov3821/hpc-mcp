"""Protected entrypoint; no application imports before the installation lease."""

import json
import sys

from .installation_guard import GuardError, startup_paths, using

DRAIN_COMMANDS = frozenset({'monitor-stop', 'monitor-status', 'sync-operation',
                            'version', '--version', '--help', '-h'})


def main():
    state, config, action = startup_paths(sys.argv[1:])
    try:
        with using('serve' if action == 'serve' else 'cli', state, config,
                   drain_only=action in DRAIN_COMMANDS):
            from .cli import _main
            return _main()
    except GuardError as error:
        print(json.dumps(error.result()), file=sys.stderr if action == 'serve' else sys.stdout)
        raise SystemExit(75) from None


def background(kind, callback):
    if len(sys.argv) != 3:
        raise SystemExit('background entrypoint requires state path and operation identity')
    try:
        with using(kind, sys.argv[1]):
            return callback()
    except GuardError as error:
        print(json.dumps(error.result()), file=sys.stderr)
        raise SystemExit(75) from None
