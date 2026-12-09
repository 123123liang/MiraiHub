"""Scheduled health check and bounded recovery for the bridge service itself."""
import json
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

HEALTH_URL = os.getenv('WB_UPGRADE_HEALTH_URL',
                       'http://127.0.0.1:8791/__upgrade_health')
SERVICE_UNIT = os.getenv('WB_UPGRADE_SERVICE_UNIT',
                         'wb2api-upgrade-gate.service')
BRIDGE_TASK_NAME = os.getenv('WB_UPGRADE_BRIDGE_TASK_NAME',
                             'MiraiHub-Codex-Bridge')
STATE_DIRECTORY = Path(os.getenv(
    'WB_UPGRADE_PROBE_STATE_DIRECTORY',
    os.getenv('STATE_DIRECTORY') or
    (Path(os.getenv('PROGRAMDATA', 'C:/ProgramData')) / 'MiraiHub' /
     'upgrade-gate-probe' if os.name == 'nt' else
     '/var/lib/wb2api-upgrade-gate-probe')))
FAILURE_FILE = STATE_DIRECTORY / 'consecutive-failures'
FAILURE_THRESHOLD = 3
MAX_RESTARTS_PER_HOUR = 5
MAX_RESTART_BACKOFF = 300


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_strict_health_url(url):
    """Allow only a loopback HTTP health endpoint with no redirect surface."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        is_loopback = (host == 'localhost' or
                       ipaddress.ip_address(host).is_loopback)
        parsed.port  # force malformed-port validation
    except (ValueError, TypeError):
        return False
    return (parsed.scheme == 'http' and is_loopback
            and parsed.path == '/__upgrade_health'
            and not parsed.query and not parsed.fragment
            and parsed.username is None and parsed.password is None)


def health_check(url=HEALTH_URL, timeout=2):
    """Return bridge process health; backend_ready=false is not a bridge failure."""
    if not is_strict_health_url(url):
        return False
    request = Request(url, headers={'Cache-Control': 'no-store'})
    try:
        # This supervisor probes only loopback; ambient system proxy settings
        # must never redirect its health check elsewhere.
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read())
    except (OSError, URLError, TimeoutError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get('ok') is True


def _read_state(state_file):
    try:
        content = state_file.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        content = ''
    except OSError:
        raise
    try:
        state = json.loads(content)
    except ValueError:
        try:
            # Read state written by the first probe prototype.
            state = {'failures': int(content)}
        except ValueError:
            if content:
                raise ValueError('Probe state file is not valid JSON')
            state = {}
    if isinstance(state, int):
        state = {'failures': state}
    elif not isinstance(state, dict):
        raise ValueError('Probe state root must be a JSON object')
    if not isinstance(state.get('restart_times', []), list):
        raise ValueError('Probe restart history must be a JSON list')
    try:
        normalized = {
            'failures': max(0, int(state.get('failures', 0) or 0)),
            'restart_failures': max(0, int(state.get('restart_failures', 0) or 0)),
            'cooldown_until': max(0.0, float(state.get('cooldown_until', 0) or 0)),
            'restart_times': [float(value) for value in state.get('restart_times', [])
                              if isinstance(value, (int, float))],
        }
    except (TypeError, ValueError):
        raise ValueError('Probe state contains invalid fields')
    if (not math.isfinite(normalized['cooldown_until'])
            or not all(math.isfinite(value) for value in normalized['restart_times'])):
        raise ValueError('Probe state contains non-finite values')
    return normalized


def _write_state(state_file, state):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_file.with_name(state_file.name + '.tmp')
    temporary.write_text(json.dumps(state, separators=(',', ':')), encoding='utf-8')
    temporary.replace(state_file)


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def windows_restart_task(task_name=BRIDGE_TASK_NAME, *, runner=subprocess.run,
                         expected_script=None, expected_python_exe=None,
                         expected_project_root=None, expected_port=None,
                         expected_backend=None, health_url=None):
    """Restart only the bridge's own Task Scheduler task, with a bounded stop."""
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', task_name):
        raise ValueError('Invalid bridge task name')
    health_url = health_url or HEALTH_URL
    if not is_strict_health_url(health_url):
        raise ValueError('Invalid bridge health URL')
    script = r'''
$ErrorActionPreference = 'Stop'
$taskName = '__TASK_NAME__'
$taskPath = '\'
$expectedScript = __EXPECTED_SCRIPT__
$expectedPython = __EXPECTED_PYTHON__
$expectedProject = __EXPECTED_PROJECT__
$expectedPort = __EXPECTED_PORT__
$expectedBackend = __EXPECTED_BACKEND__
$healthUrl = __HEALTH_URL__
function Test-ExactQuotedArgument([string]$arguments, [string]$name, [string]$value) {
    if (-not $value) { return $true }
    $pattern = '(?:^|\s)' + [regex]::Escape($name) + '\s+"' +
        [regex]::Escape($value) + '"(?=\s|$)'
    return $arguments -match $pattern
}
function Test-QuotedToken([string]$arguments, [string]$value) {
    if (-not $value) { return $true }
    return $arguments -match ('(?:^|\s)"' + [regex]::Escape($value) + '"(?=\s|$)')
}
function Test-BridgeHealth {
    $request = $null
    $response = $null
    $reader = $null
    try {
        $request = [Net.HttpWebRequest]::Create($healthUrl)
        $request.Method = 'GET'
        $request.Proxy = $null
        $request.AllowAutoRedirect = $false
        $request.Timeout = 2000
        $response = [Net.HttpWebResponse]$request.GetResponse()
        if ([int]$response.StatusCode -ne 200) { return $false }
        $reader = New-Object IO.StreamReader($response.GetResponseStream())
        $payload = $reader.ReadToEnd() | ConvertFrom-Json
        return $payload.ok -eq $true
    } catch {
        return $false
    } finally {
        if ($reader) { $reader.Dispose() }
        if ($response) { $response.Dispose() }
    }
}
function Assert-BridgeTaskIdentity {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop
    if (@($task.Actions).Count -ne 1) { throw 'Unexpected bridge task action count' }
    $action = $task.Actions[0]
    if ($expectedPython -and [IO.Path]::GetFullPath($action.Execute) -ine [IO.Path]::GetFullPath($expectedPython)) {
        throw 'Bridge task executable does not match the installed Python path'
    }
    if ($expectedProject -and $action.WorkingDirectory -ine $expectedProject) {
        throw 'Bridge task working directory does not match the installed project'
    }
    if (-not (Test-ExactQuotedArgument $action.Arguments '--project-root' $expectedProject)) {
        throw 'Bridge task action does not use the expected project argument'
    }
    if (-not (Test-ExactQuotedArgument $action.Arguments '--backend' $expectedBackend)) {
        throw 'Bridge task action does not use the expected backend argument'
    }
    if ($expectedScript -and -not (Test-QuotedToken $action.Arguments $expectedScript)) {
        throw 'Bridge task action does not invoke the expected launcher'
    }
    if ($expectedPort -and $action.Arguments -notmatch ('(?<!\d)--port\s+"?' + $expectedPort + '"?(?!\d)')) {
        throw 'Bridge task action does not use the expected port'
    }
}
Assert-BridgeTaskIdentity
try { Stop-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue } catch {}
$deadline = [DateTime]::UtcNow.AddSeconds(20)
while ([DateTime]::UtcNow -lt $deadline) {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop
    if ([string]$task.State -eq 'Ready') {
        Assert-BridgeTaskIdentity
        Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop
        $healthDeadline = [DateTime]::UtcNow.AddSeconds(15)
        while ([DateTime]::UtcNow -lt $healthDeadline) {
            if (Test-BridgeHealth) { exit 0 }
            Start-Sleep -Milliseconds 500
        }
        throw 'Bridge task started but did not pass its own health probe before the deadline'
    }
    Start-Sleep -Milliseconds 250
}
throw 'Timed out waiting for the bridge task to stop'
'''.replace('__TASK_NAME__', task_name)
    script = script.replace('__EXPECTED_SCRIPT__', _ps_quote(expected_script or ''))
    script = script.replace('__EXPECTED_PYTHON__', _ps_quote(expected_python_exe or ''))
    script = script.replace('__EXPECTED_PROJECT__', _ps_quote(expected_project_root or ''))
    script = script.replace('__EXPECTED_PORT__', _ps_quote(str(expected_port or '')))
    script = script.replace('__EXPECTED_BACKEND__', _ps_quote(expected_backend or ''))
    script = script.replace('__HEALTH_URL__', _ps_quote(health_url))
    runner(['powershell.exe', '-NoProfile', '-NonInteractive',
            '-ExecutionPolicy', 'Bypass', '-Command', script],
           check=True, timeout=45, capture_output=True, text=True)


def _restart_target():
    if os.name == 'nt':
        return lambda: windows_restart_task(BRIDGE_TASK_NAME)
    return lambda: subprocess.run(
        ['/usr/bin/systemctl', 'restart', '--no-block', SERVICE_UNIT],
        check=True, timeout=5)


def probe_once(state_file=FAILURE_FILE, *, check=health_check, restart=None,
               threshold=FAILURE_THRESHOLD, now=None,
               max_restarts_per_hour=MAX_RESTARTS_PER_HOUR,
               allow_restart=True, alert_only=False):
    """Check the bridge; restart only after several consecutive bridge failures."""
    state_file = Path(state_file)
    now = time.time() if now is None else now
    if max_restarts_per_hour < 1:
        raise ValueError('At least one restart attempt per hour must be allowed')
    if check():
        try:
            state_file.unlink(missing_ok=True)
        except OSError:
            return 'state-error'
        return 'healthy'

    if not allow_restart:
        return 'startup-grace'
    try:
        state = _read_state(state_file)
    except (OSError, ValueError):
        return 'state-error'
    if now < state['cooldown_until']:
        return 'cooldown'
    state['restart_times'] = [stamp for stamp in state['restart_times']
                              if now - stamp < 3600]
    state['failures'] += 1
    if state['failures'] < threshold:
        try:
            _write_state(state_file, state)
        except OSError:
            return 'state-error'
        return 'failure-counted'

    if alert_only:
        # Never restart a bridge that owns an in-memory queue. Alert at most
        # once per minute so a persistent failure does not flood the log.
        state['failures'] = 0
        state['cooldown_until'] = now + 60
        try:
            _write_state(state_file, state)
        except OSError:
            return 'state-error'
        return 'alert-only'

    if len(state['restart_times']) >= max_restarts_per_hour:
        state['cooldown_until'] = state['restart_times'][0] + 3600
        try:
            _write_state(state_file, state)
        except OSError:
            return 'state-error'
        return 'restart-suppressed'

    # Persist the attempt budget before acting. If the scheduler action or the
    # later status update fails, the next probe still observes the cooldown.
    state['restart_failures'] += 1
    state['failures'] = 0
    state['restart_times'].append(now)
    state['cooldown_until'] = now + min(
        MAX_RESTART_BACKOFF,
        15 * (2 ** min(5, state['restart_failures'] - 1)))
    try:
        _write_state(state_file, state)
    except OSError:
        return 'state-error'

    if restart is None:
        restart = _restart_target()
    try:
        restart()
    except (OSError, subprocess.SubprocessError):
        state['failures'] = threshold
        state['cooldown_until'] = now + min(
            MAX_RESTART_BACKOFF,
            15 * (2 ** min(5, state['restart_failures'] - 1)))
        try:
            _write_state(state_file, state)
        except OSError:
            pass
        return 'restart-failed'
    return 'restart-requested'


def watch(*, state_file=FAILURE_FILE, check=health_check, restart=None,
          interval=5, stop_event=None, iterations=None, sleep=time.sleep,
          report=print, initial_grace=60, monotonic=time.monotonic,
          alert_only=False):
    """Run the independent lightweight probe loop used by Windows startup tasks."""
    if interval <= 0:
        raise ValueError('Probe interval must be positive')
    count = 0
    boot_grace_deadline = monotonic() + max(0.0, initial_grace)
    while stop_event is None or not stop_event.is_set():
        now = monotonic()
        report('bridge health: ' + probe_once(
            state_file, check=check, restart=restart,
            allow_restart=now >= boot_grace_deadline,
            alert_only=alert_only))
        count += 1
        if iterations is not None and count >= iterations:
            return
        if stop_event is None:
            sleep(interval)
        elif stop_event.wait(interval):
            return


def _file_reporter(log_file):
    log_file = Path(log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('upgrade_gate_probe')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = RotatingFileHandler(
            log_file, maxBytes=1024 * 1024, backupCount=2, encoding='utf-8')
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(handler)
    return logger.info


def main():
    import argparse

    try:
        default_interval = float(os.getenv('WB_UPGRADE_PROBE_INTERVAL_SECONDS', '5'))
    except (TypeError, ValueError):
        default_interval = 5
    parser = argparse.ArgumentParser(description='Probe and recover the bridge only')
    parser.add_argument('--watch', action='store_true',
                        help='run a persistent periodic probe loop')
    parser.add_argument('--interval', type=float, default=default_interval)
    parser.add_argument('--state-file', type=Path, default=FAILURE_FILE)
    parser.add_argument('--log-file', type=Path,
                        default=FAILURE_FILE.with_name('probe.log'))
    parser.add_argument('--health-url', default=HEALTH_URL)
    parser.add_argument('--bridge-task-name', default=BRIDGE_TASK_NAME)
    parser.add_argument('--bridge-python-exe')
    parser.add_argument('--bridge-project-root')
    parser.add_argument('--bridge-task-script')
    parser.add_argument('--bridge-port', type=int)
    parser.add_argument('--bridge-backend')
    parser.add_argument('--initial-grace', type=float, default=60)
    parser.add_argument('--health-timeout', type=float, default=10)
    parser.add_argument('--alert-only', action='store_true',
                        help='never restart the bridge; only log a health alert')
    parser.add_argument('--service-unit', default=SERVICE_UNIT)
    args = parser.parse_args()
    if not 1 <= args.interval <= 60:
        parser.error('interval must be between 1 and 60 seconds')
    if not 0 <= args.initial_grace <= 300:
        parser.error('initial-grace must be between 0 and 300 seconds')
    if not is_strict_health_url(args.health_url):
        parser.error('health-url must be an HTTP loopback /__upgrade_health URL without query or redirect surface')
    if args.bridge_port is not None:
        try:
            health_port = urlsplit(args.health_url).port
        except ValueError:
            parser.error('health-url has an invalid port')
        if health_port != args.bridge_port:
            parser.error('health-url port must match bridge-port')
    report = _file_reporter(args.log_file)
    check = lambda: health_check(args.health_url, timeout=args.health_timeout)
    if os.name == 'nt':
        restart = lambda: windows_restart_task(
            args.bridge_task_name, expected_script=args.bridge_task_script,
            expected_python_exe=args.bridge_python_exe,
            expected_project_root=args.bridge_project_root,
            expected_port=args.bridge_port, expected_backend=args.bridge_backend,
            health_url=args.health_url)
    else:
        restart = lambda: subprocess.run(
            ['/usr/bin/systemctl', 'restart', '--no-block', args.service_unit],
            check=True, timeout=5)
    if args.watch:
        watch(state_file=args.state_file, check=check, restart=restart,
              interval=args.interval, report=report,
              initial_grace=args.initial_grace, alert_only=args.alert_only)
        return 0
    result = probe_once(args.state_file, check=check, restart=restart,
                        alert_only=args.alert_only)
    report('bridge health: ' + result)
    return 1 if result == 'restart-failed' else 0


if __name__ == '__main__':
    raise SystemExit(main())
