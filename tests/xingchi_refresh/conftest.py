"""Isolate refresh tests from deployment configuration and external services."""
import os
import socket

import pytest


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    for name in list(os.environ):
        if name.startswith(('ADMIN_', 'XINGCHI_', 'QIMEI_', 'MARVIS_', 'MIRAIHUB_')):
            patch.delenv(name, raising=False)
    root = config._tmp_path_factory.getbasetemp()
    values = {
        'WORKBUDDY_DESKTOP': '1',
        'APP_ENV': 'dev',
        'ADMIN_DATABASE_URL': 'sqlite:///' + (root / 'bootstrap.sqlite3').as_posix(),
        'ADMIN_CLIENT_AUTH_DIR': str(root / 'client-auth'),
        'ADMIN_CLIENT_SETTINGS_PATH': str(root / 'client-settings.json'),
        'ADMIN_CLIENT_DB_PATH': str(root / 'client.sqlite3'),
        'XINGCHI_OBSERVE': '0',
        'MIRAIHUB_MARVIS_IPC': '0',
        'MIRAIHUB_QIMEI_AUTOROTATE': '0',
        'MIRAIHUB_SHELL_REUSE_EXTERNAL': '0',
    }
    for name, value in values.items():
        patch.setenv(name, value)

    def unavailable(*args, **kwargs):
        raise AssertionError('refresh tests must use synthetic network responses')

    for name in ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'gethostbyaddr'):
        patch.setattr(socket, name, unavailable)
    for name in ('connect', 'connect_ex', 'bind', 'sendto'):
        patch.setattr(socket.socket, name, unavailable)

    from admin.platform import loader

    patch.setattr(loader, 'BUILTIN', (
        'admin.platform.workbuddy',
        'admin.platform.wps_lingxi',
        'admin.platform.xingchi',
    ))
    loader.load_platforms()
