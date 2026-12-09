"""Drain-and-restart the bridge for code updates without losing queued work.

The bridge owns an in-memory queue, so replacing its code is only safe when the
queue is empty. This helper asks the bridge to seal and drain, waits until it
reports ``drained``, then restarts the scheduled task (or a caller-provided
command) and verifies the new process is healthy.

Usage (Task Scheduler / operator):
    python bridge_update.py --health-url http://127.0.0.1:8792/__upgrade_health \
        --task-name MiraiHub-Codex-Bridge --expect-version v3-20261209
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener():
    return build_opener(ProxyHandler({}), _NoRedirect())


def post_json(url, payload, timeout=10):
    body = json.dumps(payload).encode("utf-8")
    request = Request(url, data=body, method="POST",
                      headers={"Content-Type": "application/json"})
    with _opener().open(request, timeout=timeout) as response:
        return response.status, json.loads(response.read() or b"{}")


def get_json(url, timeout=5):
    request = Request(url, headers={"Cache-Control": "no-store"})
    with _opener().open(request, timeout=timeout) as response:
        return response.status, json.loads(response.read() or b"{}")


def _base_url(health_url):
    parsed = urllib.parse.urlsplit(health_url)
    return "%s://%s" % (parsed.scheme, parsed.netloc)


def drain(base, timeout=120):
    status, payload = post_json(base + "/__bridge/drain", {"timeout": timeout},
                                timeout=timeout + 15)
    return status, payload


def wait_healthy(health_url, expect_version=None, timeout=90):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            status, payload = get_json(health_url)
        except (OSError, urllib.error.URLError, ValueError):
            last = "unreachable"
            time.sleep(0.5)
            continue
        last = payload
        if status == 200 and payload.get("ok") is True:
            if expect_version is None or payload.get("version") == expect_version:
                return True, payload
        time.sleep(0.5)
    return False, last


def restart_task(task_name):
    subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                    "Stop-ScheduledTask -TaskName '%s'" % task_name],
                   check=True, timeout=60, capture_output=True, text=True)
    time.sleep(3)
    subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                    "Start-ScheduledTask -TaskName '%s'" % task_name],
                   check=True, timeout=60, capture_output=True, text=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Drain and restart the bridge")
    parser.add_argument("--health-url",
                        default="http://127.0.0.1:8792/__upgrade_health")
    parser.add_argument("--task-name", default="MiraiHub-Codex-Bridge")
    parser.add_argument("--expect-version")
    parser.add_argument("--drain-timeout", type=float, default=120)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    base = _base_url(args.health_url)
    try:
        status, payload = get_json(args.health_url)
    except (OSError, urllib.error.URLError, ValueError) as exc:
        print("bridge unreachable: %s" % exc)
        return 2
    before = payload
    print("before: version=%s active=%s sealed=%s"
          % (payload.get("version"), payload.get("active"),
             payload.get("sealed")))

    if args.dry_run:
        print("dry-run: would drain then restart %s" % args.task_name)
        return 0

    status, drained = drain(base, args.drain_timeout)
    print("drain: http=%s payload=%s" % (status, drained))
    if status != 200 or not drained.get("drained"):
        print("drain did not complete: %s active" % drained.get("active"))
        return 3

    restart_task(args.task_name)
    ok, after = wait_healthy(args.health_url,
                             expect_version=args.expect_version)
    if not ok:
        print("post-restart health failed: %s" % after)
        return 4
    print("after: version=%s ok=%s active=%s"
          % (after.get("version"), after.get("ok"), after.get("active")))
    if before.get("version") == after.get("version") and args.expect_version:
        print("warning: version unchanged (%s)" % after.get("version"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
