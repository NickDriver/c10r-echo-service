"""
Docker HEALTHCHECK for echo-service.

Exits 0 if the worker's heartbeat file was touched in the last 90 seconds.
Exits 1 otherwise — Docker will mark the container unhealthy and (if a
restart policy is configured) restart it.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

HEALTH_FILE = Path(os.getenv("HEALTH_FILE", "/tmp/echo-service.alive"))
MAX_AGE_SECONDS = int(os.getenv("HEALTH_MAX_AGE_SECONDS", "90"))


def main() -> int:
    if not HEALTH_FILE.exists():
        print(f"unhealthy: {HEALTH_FILE} missing", file=sys.stderr)
        return 1

    try:
        age = time.time() - HEALTH_FILE.stat().st_mtime
    except OSError as e:
        print(f"unhealthy: stat failed: {e}", file=sys.stderr)
        return 1

    if age > MAX_AGE_SECONDS:
        print(f"unhealthy: heartbeat age {age:.0f}s > {MAX_AGE_SECONDS}s", file=sys.stderr)
        return 1

    print(f"healthy: heartbeat age {age:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
