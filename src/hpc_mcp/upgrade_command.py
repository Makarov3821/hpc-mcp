"""Independent command watchdog retaining inherited upgrade locks across parent death."""

import json
import os
import signal
import subprocess
import sys
import time


def main():
    parent = int(sys.argv[1])
    timeout = float(sys.argv[2])
    descriptors = tuple(json.loads(sys.argv[3]))
    argv = json.loads(sys.argv[4])
    stopped = [False]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.__setitem__(0, True))
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=sys.stdout,
                               stderr=subprocess.STDOUT, pass_fds=descriptors,
                               start_new_session=True)
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if stopped[0] or os.getppid() != parent or time.monotonic() > deadline \
                or os.fstat(1).st_size > 2 * 1024 * 1024:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return 75
        time.sleep(0.03)
    return process.returncode


if __name__ == '__main__':
    sys.exit(main())
