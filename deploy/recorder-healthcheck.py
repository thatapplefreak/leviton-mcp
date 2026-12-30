"""Exit 0 when the recorder process is still running.

The recorder opens no listener. A cheap check is that PID 1 is alive; Docker already
restarts the container if that process exits.
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    try:
        os.kill(1, 0)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
