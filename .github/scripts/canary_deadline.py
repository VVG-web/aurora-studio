"""Exit with an observable failure before the macOS canary job's outer limit."""
import os
import signal
import subprocess
import sys


def main() -> int:
    with subprocess.Popen(sys.argv[2:], start_new_session=True) as child:
        try:
            return child.wait(timeout=int(sys.argv[1]))
        except subprocess.TimeoutExpired:
            # Only the process group created by this step, never the runner or user session.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            print('::error::Canary exceeded its internal deadline', file=sys.stderr)
            return 124


if __name__ == '__main__':
    sys.exit(main())
