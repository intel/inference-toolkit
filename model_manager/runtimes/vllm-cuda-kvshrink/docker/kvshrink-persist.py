#!/usr/bin/env python3
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Persist the KV pool's DDR groups to its storage volume (IAXL_CACHE_DIR) every KVSHRINK_PERSIST_INTERVAL_S seconds.

IAXL writes to disk only when asked (POST /v1/cache/persist) and drops unpersisted groups when it evicts them from DDR,
so without this the storage tier stays empty. IAXL never removes persisted groups or caps the disk, so a round is
skipped while the volume is KVSHRINK_PERSIST_MAX_USED_PCT (default 90) percent full or more. Started in the background
by kvshrink-entrypoint.sh, in the process that holds the pool: the vLLM pod, or the remote pool daemon.
"""
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request


def persist_once(url: str, path: str, max_used_pct: float) -> str:
    """One round: what it did, for the log."""
    usage = shutil.disk_usage(path)
    if usage.used * 100 >= usage.total * max_used_pct:
        return f"skipped: {path} is {usage.used * 100 // usage.total}% full"
    request = urllib.request.Request(url, data=json.dumps({"count": 1_000_000}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=300) as response:  # nosec B310: a fixed http://127.0.0.1 URL
        result = json.loads(response.read() or b"{}")
    return f"persisted: {result}"


def main() -> None:
    interval = int(os.environ["KVSHRINK_PERSIST_INTERVAL_S"])
    url = f"http://127.0.0.1:{int(os.environ.get('IAXL_API_CONTROLLER_PORT', '18700'))}/v1/cache/persist"
    path = os.environ.get("IAXL_CACHE_DIR", "/kvstore")
    max_used_pct = float(os.environ.get("KVSHRINK_PERSIST_MAX_USED_PCT", "90"))
    while True:
        time.sleep(interval)
        try:
            print(f"kvshrink-persist: {persist_once(url, path, max_used_pct)}", file=sys.stderr, flush=True)
        except (OSError, ValueError, urllib.error.URLError) as e:  # IAXL not up yet, or restarting: try next round
            print(f"kvshrink-persist: {e}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
