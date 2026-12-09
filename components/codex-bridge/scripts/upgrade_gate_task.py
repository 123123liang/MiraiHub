"""Task Scheduler entry point for the standalone Codex gateway bridge."""
import argparse
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys


def _acquire_single_instance(port):
    """Windows named mutex; returns a handle that must stay referenced."""
    if os.name != 'nt':
        return None
    kernel32 = ctypes.windll.kernel32
    name = 'Global\\MiraiHub-Codex-Bridge-%d' % int(port)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise OSError('CreateMutexW failed')
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        raise SystemExit(0)
    return handle


def _configure_logging(log_file):
    if not log_file:
        return
    path = Path(log_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        path, maxBytes=8 * 1024 * 1024, backupCount=5, encoding='utf-8')
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s %(name)s %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    for name in ('uvicorn', 'uvicorn.error', 'codex_bridge'):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        logger.propagate = False


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the Codex gateway bridge')
    parser.add_argument('--project-root', type=Path, required=True)
    parser.add_argument('--backend', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--marker', type=Path)
    parser.add_argument('--max-wait', type=int, default=900)
    parser.add_argument('--upload-idle', type=int, default=120)
    parser.add_argument('--probe-interval', type=int, default=5)
    parser.add_argument('--max-active', type=int, default=5000)
    parser.add_argument('--max-attempts', type=int, default=3)
    parser.add_argument('--max-response-bytes', type=int,
                        default=64 * 1024 * 1024)
    parser.add_argument('--version', default='v3-20261209')
    parser.add_argument('--passthrough', action='store_true',
                        help='transparently proxy non-Codex paths instead of 404')
    parser.add_argument('--config-file', type=Path)
    parser.add_argument('--log-file', type=Path)
    args = parser.parse_args(argv)

    project_root = args.project_root.resolve()
    if not (project_root / 'scripts' / 'upgrade_gate.py').is_file():
        parser.error('project root does not contain scripts/upgrade_gate.py')
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    if not 30 <= args.max_wait <= 900:
        parser.error('max-wait must be between 30 and 900 seconds')
    if not 5 <= args.upload_idle <= 600:
        parser.error('upload-idle must be between 5 and 600 seconds')
    if not 1 <= args.probe_interval <= 60:
        parser.error('probe-interval must be between 1 and 60 seconds')
    if not 1 <= args.max_active <= 5000:
        parser.error('max-active must be between 1 and 5000')
    if not 1 <= args.max_attempts <= 10:
        parser.error('max-attempts must be between 1 and 10')

    _configure_logging(args.log_file)
    handle = _acquire_single_instance(args.port)

    sys.path.insert(0, str(project_root))
    os.environ['WB_UPGRADE_BACKEND'] = args.backend
    if args.marker:
        os.environ['WB_UPGRADE_MARKER'] = str(args.marker.resolve())
    os.environ['WB_UPGRADE_MAX_WAIT_SECONDS'] = str(args.max_wait)
    os.environ['WB_UPGRADE_UPLOAD_IDLE_SECONDS'] = str(args.upload_idle)
    os.environ['WB_UPGRADE_PROBE_INTERVAL_SECONDS'] = str(args.probe_interval)
    os.environ['WB_UPGRADE_MAX_ACTIVE'] = str(args.max_active)
    os.environ['WB_UPGRADE_MAX_ATTEMPTS'] = str(args.max_attempts)
    os.environ['WB_UPGRADE_MAX_RESPONSE_BYTES'] = str(args.max_response_bytes)
    os.environ['WB_UPGRADE_VERSION'] = args.version
    os.environ['WB_UPGRADE_PASSTHROUGH'] = '1' if args.passthrough else '0'
    if args.config_file:
        os.environ['WB_UPGRADE_CONFIG_FILE'] = str(args.config_file.resolve())

    import uvicorn

    uvicorn.run('scripts.upgrade_gate:app', host='127.0.0.1', port=args.port,
                access_log=False, timeout_graceful_shutdown=20)
    del handle
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
