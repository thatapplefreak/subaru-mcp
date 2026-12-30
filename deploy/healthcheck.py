"""Liveness probe: POST /mcp with no token must answer 401.

The check never signs in and never calls a tool, so it cannot reach the car
or the garage opener.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

PORT = os.environ.get("SUBARU_MCP_PORT", "8765")
URL = f"http://127.0.0.1:{PORT}/mcp"


def main() -> int:
    request = urllib.request.Request(
        URL,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Host": f"127.0.0.1:{PORT}",
        },
    )
    try:
        urllib.request.urlopen(request, timeout=3)  # noqa: S310 (loopback HTTP only)
    except urllib.error.HTTPError as exc:
        return 0 if exc.code == 401 else 1
    except OSError:
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
