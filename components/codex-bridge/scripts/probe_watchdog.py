"""Outer watchdog: restarts the probe loop only, never the bridge or gateway.

The probe owns the "is the bridge healthy" decision. If the probe itself dies,
nobody watches the bridge, so this watchdog starts the probe task again. It
never inspects gateway readiness and never restarts the bridge.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time


def task_state(task_name):
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "(Get-ScheduledTask -TaskName '%s').State" % task_name],
        capture_output=True, text=True, timeout=30)
    return (result.stdout or "").strip()


def probe_process_running(marker):
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match '%s' } | "
         "Measure-Object | Select-Object -ExpandProperty Count" % marker],
        capture_output=True, text=True, timeout=30)
    try:
        return int((result.stdout or "0").strip()) > 0
    except ValueError:
        return False


def start_task(task_name):
    subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                    "Start-ScheduledTask -TaskName '%s'" % task_name],
                   check=True, timeout=60, capture_output=True, text=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Restart the bridge probe if dead")
    parser.add_argument("--task-name", default="MiraiHub-Codex-Bridge-Probe")
    parser.add_argument("--marker", default="upgrade_gate_probe.py")
    parser.add_argument("--grace", type=float, default=20)
    args = parser.parse_args(argv)

    state = task_state(args.task_name)
    running = probe_process_running(args.marker)
    if running and state.lower().startswith("running"):
        print(json.dumps({"action": "idle", "task_state": state,
                          "probe_process": True}))
        return 0
    if state.lower().startswith("running") and not running:
        # Task says running but the process is gone: give it a moment.
        time.sleep(args.grace)
        if probe_process_running(args.marker):
            print(json.dumps({"action": "idle", "task_state": state,
                              "probe_process": True}))
            return 0
    start_task(args.task_name)
    print(json.dumps({"action": "probe-started", "task_state": state,
                      "probe_process": running}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
