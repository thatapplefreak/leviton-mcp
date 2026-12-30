"""Exit 0 when the HTTP server is up and still requires sign-in.

POST /mcp with no token must answer 401. That check does not call My Leviton, GitHub
or any tool.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

PORT = os.environ.get("LEVITON_MCP_PORT", "8766")
URL = f"http://127.0.0.1:{PORT}/mcp"


def main() -> int:
    request = urllib.request.Request(URL, data=b"{}", method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Host", f"127.0.0.1:{PORT}")
    try:
        urllib.request.urlopen(request, timeout=3)  # noqa: S310  # fixed http://127.0.0.1 URL
    except urllib.error.HTTPError as exc:
        return 0 if exc.code == 401 else 1
    except OSError:
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
