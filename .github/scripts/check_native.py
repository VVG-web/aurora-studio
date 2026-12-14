"""Required native CI inputs; do not let absent tools or history produce a green shard."""
from __future__ import annotations

import subprocess
import sys

HISTORY = ('6b8e8669f66cf910000aa41ed5f3de7501b112db', 'refs/tags/v1.140.0',
           'refs/tags/v1.157.1', 'refs/tags/v1.169.0')


def main() -> int:
    for tool in ('node', 'pandoc'):
        try:
            subprocess.run([tool, '--version'], check=True)
        except (OSError, subprocess.CalledProcessError):
            print(f'Required native tool not runnable: {tool}', file=sys.stderr)
            return 1
    for rev in HISTORY:
        if subprocess.run(['git', 'cat-file', '-e', rev + '^{commit}'], capture_output=True).returncode:
            print(f'Required migration revision is missing: {rev}', file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
