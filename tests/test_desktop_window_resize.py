"""无边框窗口缩放的 UI 线程与捕获释放合同，不启动服务或真实窗口。"""
from __future__ import annotations

import ctypes
import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from desktop import app as desktop_app


class FakeNative:
    def __init__(self):
        self.IsDisposed = False
        self.WindowState = "Normal"
        self.Handle = SimpleNamespace(ToInt64=lambda: 0x123456789)
        self.pending = []

    def BeginInvoke(self, callback):
        self.pending.append(callback)


class WindowResizeTests(unittest.TestCase):
    def setUp(self):
        self.native = FakeNative()
        self.window = SimpleNamespace(native=self.native)
        self.events = []
        self.user32 = SimpleNamespace(
            ReleaseCapture=mock.Mock(side_effect=lambda: self.events.append("release")),
            PostMessageW=mock.Mock(side_effect=lambda *args: self.events.append(("post", args))),
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(desktop_app.os, "name", "nt"))
        stack.enter_context(mock.patch.dict(sys.modules, {"System": SimpleNamespace(Action=lambda callback: callback)}))
        self.dll = stack.enter_context(mock.patch.object(desktop_app.ctypes, "WinDLL",
                                                        return_value=self.user32, create=True))

    def test_capture_is_released_before_size_message_on_ui_callback(self):
        desktop_app._begin_window_resize(self.window, 2)
        self.dll.assert_not_called()
        self.assertEqual(len(self.native.pending), 1)
        self.native.pending.pop()()
        self.assertEqual(self.events, ["release", ("post", (0x123456789, 0x0112, 0xF002, 0))])
        self.assertEqual(self.user32.ReleaseCapture.argtypes, [])
        self.assertEqual(self.user32.PostMessageW.argtypes,
                         [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t])

    def test_all_eight_bridge_edges_keep_the_native_size_commands(self):
        bridge = desktop_app.Bridge(SimpleNamespace(window=self.window))
        edges = {"left": 1, "right": 2, "top": 3, "top-left": 4, "top-right": 5,
                 "bottom": 6, "bottom-left": 7, "bottom-right": 8}
        for name, edge in edges.items():
            with self.subTest(edge=name):
                bridge.window_action("resize-" + name)
                self.native.pending.pop()()
                self.user32.PostMessageW.assert_called_with(0x123456789, 0x0112, 0xF000 + edge, 0)

    def test_window_state_is_checked_when_the_callback_runs(self):
        for state in ("Maximized", "Minimized"):
            with self.subTest(state=state):
                self.native.WindowState = "Normal"
                desktop_app._begin_window_resize(self.window, 2)
                self.native.WindowState = state
                self.native.pending.pop()()
        self.dll.assert_not_called()

    def test_disposed_window_is_skipped(self):
        desktop_app._begin_window_resize(self.window, 2)
        self.native.IsDisposed = True
        self.native.pending.pop()()
        self.dll.assert_not_called()

    def test_invalid_edges_and_absent_windows_do_not_queue(self):
        for edge in (0, 9):
            desktop_app._begin_window_resize(self.window, edge)
        desktop_app._begin_window_resize(None, 2)
        desktop_app._begin_window_resize(SimpleNamespace(native=None), 2)
        bridge = desktop_app.Bridge(SimpleNamespace(window=self.window))
        bridge.window_action("resize-unknown")
        self.assertEqual(self.native.pending, [])

    def test_other_platforms_do_not_load_windows_libraries(self):
        with mock.patch.object(desktop_app.os, "name", "posix"):
            desktop_app._begin_window_resize(self.window, 2)
        self.assertEqual(self.native.pending, [])
        self.dll.assert_not_called()

    def test_no_existing_capture_still_posts_the_size_message(self):
        self.user32.ReleaseCapture.side_effect = None
        self.user32.ReleaseCapture.return_value = False
        desktop_app._begin_window_resize(self.window, 2)
        self.native.pending.pop()()
        self.user32.PostMessageW.assert_called_once()

    def test_shutdown_during_dispatch_does_not_escape_the_ui_callback(self):
        desktop_app._begin_window_resize(self.window, 2)
        self.user32.ReleaseCapture.side_effect = OSError("capture unavailable")
        self.native.pending.pop()()
        self.user32.PostMessageW.assert_not_called()

    def test_shutdown_before_queueing_does_not_escape_the_bridge(self):
        self.native.BeginInvoke = mock.Mock(side_effect=RuntimeError("window unavailable"))
        desktop_app._begin_window_resize(self.window, 2)
        self.dll.assert_not_called()


if __name__ == "__main__":
    unittest.main()
