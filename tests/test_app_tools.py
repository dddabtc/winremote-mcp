"""Unit tests for App window actions and window-state reporting."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastmcp.exceptions import ToolError

import winremote.desktop as desktop
from winremote import __main__ as main


def _state(
    handle=123,
    title="Doc",
    cls="Notepad",
    pid=42,
    rect=(10, 20, 810, 620),
    *,
    minimized=False,
    maximized=False,
    foreground=True,
):
    state = {
        "handle": handle,
        "title": title,
        "class": cls,
        "pid": pid,
        "rect": {"x": rect[0], "y": rect[1], "width": rect[2] - rect[0], "height": rect[3] - rect[1]},
        "minimized": minimized,
        "maximized": maximized,
        "visible": True,
        "foreground": foreground,
    }
    if minimized or maximized:
        state["normal_rect"] = {"x": 10, "y": 20, "width": 800, "height": 600}
    return state


def _mock_desktop(monkeypatch, **attrs):
    mock = MagicMock()
    mock.HAS_WIN32 = True
    for key, value in attrs.items():
        setattr(mock, key, value)
    monkeypatch.setattr(main, "desktop", mock)
    return mock


class TestAppLaunch:
    def test_launch_reports_pid_and_window(self, monkeypatch):
        mock = _mock_desktop(
            monkeypatch,
            launch_app=MagicMock(
                return_value={"name": "notepad", "pid": 1234, "handle": 123, "state": _state(), "error": None}
            ),
        )
        out = main.App(action="launch", name="notepad")
        mock.launch_app.assert_called_once_with("notepad", "")
        assert "Launched 'notepad' (pid=1234)" in out
        assert "window: [123] 'Doc' (class Notepad, pid 42)" in out
        assert "state: normal, foreground; rect: x=10 y=20 w=800 h=600 (center 410, 320)" in out
        assert "normal rect" not in out

    def test_launch_without_window(self, monkeypatch):
        _mock_desktop(
            monkeypatch,
            launch_app=MagicMock(
                return_value={
                    "name": "slow",
                    "pid": 77,
                    "handle": 0,
                    "state": None,
                    "error": "no window appeared within 8s",
                }
            ),
        )
        out = main.App(action="launch", name="slow")
        assert "Launched 'slow' (pid=77)" in out
        assert "not found — no window appeared within 8s" in out

    def test_launch_error_without_pid(self, monkeypatch):
        _mock_desktop(
            monkeypatch,
            launch_app=MagicMock(return_value={"name": "bad", "pid": 0, "handle": 0, "state": None, "error": "boom"}),
        )
        out = main.App(action="launch", name="bad")
        assert "Launched 'bad'" in out and "pid=" not in out
        assert "not found — boom" in out

    def test_launch_keeps_string_result_for_compat(self, monkeypatch):
        _mock_desktop(monkeypatch, launch_app=MagicMock(return_value="Launched notepad"))
        assert main.App(action="launch", name="notepad") == "Launched notepad"


class TestAppWindowActions:
    def test_resize_by_handle_reports_new_rect(self, monkeypatch):
        state = _state(rect=(10, 20, 1210, 820))
        mock = _mock_desktop(monkeypatch, resize_window=MagicMock(return_value=state))
        out = main.App(action="resize", handle=123, width=1200, height=800)
        mock.resize_window.assert_called_once_with(123, 1200, 800)
        assert "Resized window [123] to 1200x800" in out
        assert "rect: x=10 y=20 w=1200 h=800 (center 610, 420)" in out

    def test_resize_by_name(self, monkeypatch):
        mock = _mock_desktop(
            monkeypatch,
            find_window=MagicMock(return_value=123),
            resize_window=MagicMock(return_value=_state(rect=(10, 20, 1210, 820))),
        )
        out = main.App(action="resize", name="notepad", width=1200, height=800)
        mock.find_window.assert_called_once_with("notepad")
        mock.resize_window.assert_called_once_with(123, 1200, 800)
        assert "Resized window [123]" in out

    def test_resize_errors(self, monkeypatch):
        mock = _mock_desktop(monkeypatch, find_window=MagicMock(return_value=0))
        with pytest.raises(ToolError, match="resize requires a window handle or name"):
            main.App(action="resize", width=100, height=100)
        with pytest.raises(ToolError, match="no window matching 'zzz'"):
            main.App(action="resize", name="zzz", width=100, height=100)
        mock.resize_window = MagicMock()
        with pytest.raises(ToolError, match="positive width and height"):
            main.App(action="resize", handle=5, width=0, height=100)
        mock.resize_window.assert_not_called()

    def test_maximize(self, monkeypatch):
        state = _state(maximized=True)
        mock = _mock_desktop(monkeypatch, maximize_window=MagicMock(return_value=state))
        out = main.App(action="maximize", handle=123)
        mock.maximize_window.assert_called_once_with(123)
        assert "Maximized window [123]" in out
        assert "state: maximized, foreground; rect: x=10 y=20 w=800 h=600" in out
        assert "normal rect: x=10 y=20 w=800 h=600" in out

    def test_minimize(self, monkeypatch):
        state = _state(minimized=True, foreground=False)
        mock = _mock_desktop(
            monkeypatch,
            find_window=MagicMock(return_value=123),
            minimize_window=MagicMock(return_value=state),
        )
        out = main.App(action="minimize", name="notepad")
        mock.find_window.assert_called_once_with("notepad")
        mock.minimize_window.assert_called_once_with(123)
        assert "Minimized window [123]" in out
        assert "state: minimized; rect:" in out
        assert "normal rect: x=10 y=20 w=800 h=600" in out

    def test_close_closed(self, monkeypatch):
        mock = _mock_desktop(
            monkeypatch,
            close_window=MagicMock(
                return_value={"handle": 123, "title": "Doc", "pid": 42, "closed": True, "state": _state()}
            ),
        )
        out = main.App(action="close", handle=123)
        mock.close_window.assert_called_once_with(123)
        assert out == "Closed window [123] 'Doc' (pid 42)"

    def test_close_still_open(self, monkeypatch):
        _mock_desktop(
            monkeypatch,
            close_window=MagicMock(
                return_value={
                    "handle": 123,
                    "title": "Doc *",
                    "pid": 42,
                    "closed": False,
                    "state": _state(title="Doc *"),
                }
            ),
        )
        out = main.App(action="close", handle=123)
        assert "Sent close to window [123] 'Doc *' — still open after 1s" in out
        assert "window: [123] 'Doc *'" in out

    def test_state_action(self, monkeypatch):
        read_handle = 123
        mock = _mock_desktop(
            monkeypatch, find_window=MagicMock(return_value=read_handle), window_state=MagicMock(return_value=_state())
        )
        out = main.App(action="state", name="Doc")
        mock.window_state.assert_called_once_with(123)
        assert out.startswith("Window [123]\n")
        assert "state: normal, foreground; rect: x=10 y=20 w=800 h=600" in out

    def test_switch_reports_state(self, monkeypatch):
        mock = _mock_desktop(
            monkeypatch,
            focus_window=MagicMock(return_value="Focused window handle=123 title='Doc'"),
            find_window=MagicMock(return_value=123),
            window_state=MagicMock(return_value=_state()),
        )
        out = main.App(action="switch", name="Doc")
        mock.focus_window.assert_called_once_with(title="Doc", handle=None)
        assert out.startswith("Focused window handle=123 title='Doc'\n")
        assert "state: normal, foreground" in out

    def test_switch_no_window(self, monkeypatch):
        _mock_desktop(
            monkeypatch,
            focus_window=MagicMock(return_value="No window matching 'zzz' (best score 0)"),
            find_window=MagicMock(return_value=0),
        )
        out = main.App(action="switch", name="zzz")
        assert out == "No window matching 'zzz' (best score 0)"

    def test_unknown_action(self):
        with pytest.raises(ToolError, match="Unknown action"):
            main.App(action="bogus")


class _FakeGui:
    def __init__(self, windows):
        self.windows = windows
        self.foreground = 0
        self.moved = []
        self.shown = []
        self.posted = []
        self.close_on_post = True

    def _w(self, hwnd):
        if hwnd not in self.windows or self.windows[hwnd].get("closed"):
            raise KeyError(hwnd)
        return self.windows[hwnd]

    def GetWindowRect(self, hwnd):
        r = self._w(hwnd)["rect"]
        return (r[0], r[1], r[2], r[3])

    def GetWindowText(self, hwnd):
        return self._w(hwnd)["title"]

    def GetClassName(self, hwnd):
        return self._w(hwnd)["cls"]

    def IsIconic(self, hwnd):
        return self._w(hwnd).get("iconic", False)

    def IsZoomed(self, hwnd):
        return self._w(hwnd).get("zoomed", False)

    def IsWindowVisible(self, hwnd):
        return self._w(hwnd).get("visible", True)

    def IsWindow(self, hwnd):
        return hwnd in self.windows and not self.windows[hwnd].get("closed", False)

    def GetForegroundWindow(self):
        return self.foreground

    def GetWindowPlacement(self, hwnd):
        w = self._w(hwnd)
        normal = w.get("normal", (10, 20, 810, 620))
        show_cmd = 3 if w.get("zoomed") else 2 if w.get("iconic") else 1
        return (0, show_cmd, (-1, -1), (-1, -1), normal)

    def MoveWindow(self, hwnd, left, top, width, height, repaint):
        self.moved.append((hwnd, left, top, width, height, repaint))
        self._w(hwnd)["rect"] = (left, top, left + width, top + height)

    def ShowWindow(self, hwnd, cmd):
        self.shown.append((hwnd, cmd))
        if cmd == 3:
            self._w(hwnd)["zoomed"] = True
        elif cmd == 6:
            self._w(hwnd)["iconic"] = True

    def PostMessage(self, hwnd, msg, wparam, lparam):
        self.posted.append((hwnd, msg, wparam, lparam))
        if self.close_on_post:
            self._w(hwnd)["closed"] = True


def _install_world(monkeypatch, windows, foreground=0):
    gui = _FakeGui(windows)
    gui.foreground = foreground
    proc = SimpleNamespace(GetWindowThreadProcessId=lambda h: (0, windows[h]["pid"]))
    con = SimpleNamespace(SW_MAXIMIZE=3, SW_MINIMIZE=6, SW_SHOWMAXIMIZED=3, WM_CLOSE=0x10, SW_RESTORE=9)
    monkeypatch.setattr(desktop, "win32gui", gui)
    monkeypatch.setattr(desktop, "win32process", proc)
    monkeypatch.setattr(desktop, "win32con", con)
    monkeypatch.setattr(desktop, "HAS_WIN32", True)
    return gui


class TestDesktopWindowState:
    def test_normal_state(self, monkeypatch):
        _install_world(
            monkeypatch,
            {123: {"title": "Doc", "cls": "Notepad", "pid": 42, "rect": (10, 20, 810, 620)}},
            foreground=123,
        )
        state = desktop.window_state(123)
        assert state == _state(foreground=True)
        assert "normal_rect" not in state

    def test_minimized_state_has_normal_rect(self, monkeypatch):
        _install_world(
            monkeypatch,
            {
                123: {
                    "title": "Doc",
                    "cls": "Notepad",
                    "pid": 42,
                    "rect": (-32000, -32000, -31200, -31400),
                    "iconic": True,
                    "normal": (10, 20, 810, 620),
                }
            },
        )
        state = desktop.window_state(123)
        assert state["minimized"] is True
        assert state["maximized"] is False
        assert state["normal_rect"] == {"x": 10, "y": 20, "width": 800, "height": 600}

    def test_maximized_state(self, monkeypatch):
        _install_world(
            monkeypatch,
            {
                123: {
                    "title": "Doc",
                    "cls": "Notepad",
                    "pid": 42,
                    "rect": (0, 0, 1920, 1080),
                    "zoomed": True,
                    "normal": (10, 20, 810, 620),
                }
            },
        )
        state = desktop.window_state(123)
        assert state["maximized"] is True
        assert state["rect"] == {"x": 0, "y": 0, "width": 1920, "height": 1080}
        assert state["normal_rect"] == {"x": 10, "y": 20, "width": 800, "height": 600}

    def test_bad_handle_returns_error(self, monkeypatch):
        _install_world(monkeypatch, {})
        assert "error" in desktop.window_state(999)

    def test_find_window_fuzzy(self, monkeypatch):
        _install_world(
            monkeypatch,
            {
                1: {"title": "Untitled - Notepad", "cls": "Notepad", "pid": 10, "rect": (0, 0, 10, 10)},
                2: {"title": "Calculator", "cls": "Calc", "pid": 20, "rect": (0, 0, 10, 10)},
            },
        )
        windows = [
            desktop.WindowInfo(handle=h, title=w["title"], rect=w["rect"], visible=True, pid=w["pid"])
            for h, w in {
                1: {"title": "Untitled - Notepad", "rect": (0, 0, 10, 10), "pid": 10},
                2: {"title": "Calculator", "rect": (0, 0, 10, 10), "pid": 20},
            }.items()
        ]
        monkeypatch.setattr(desktop, "enumerate_windows", lambda: windows)
        assert desktop.find_window("notepad") == 1
        assert desktop.find_window("calc") == 2
        assert desktop.find_window("zzzz") == 0
        assert desktop.find_window("") == 0


class TestDesktopWindowActions:
    def test_resize(self, monkeypatch):
        gui = _install_world(
            monkeypatch, {123: {"title": "Doc", "cls": "Notepad", "pid": 42, "rect": (10, 20, 810, 620)}}
        )
        state = desktop.resize_window(123, 1200, 800)
        assert gui.moved == [(123, 10, 20, 1200, 800, True)]
        assert state["rect"] == {"x": 10, "y": 20, "width": 1200, "height": 800}

    def test_maximize_minimize(self, monkeypatch):
        gui = _install_world(
            monkeypatch, {123: {"title": "Doc", "cls": "Notepad", "pid": 42, "rect": (10, 20, 810, 620)}}
        )
        assert desktop.maximize_window(123)["maximized"] is True
        assert gui.shown[-1] == (123, 3)
        assert desktop.minimize_window(123)["minimized"] is True
        assert gui.shown[-1] == (123, 6)

    def test_close_closed(self, monkeypatch):
        gui = _install_world(
            monkeypatch, {123: {"title": "Doc", "cls": "Notepad", "pid": 42, "rect": (10, 20, 810, 620)}}
        )
        res = desktop.close_window(123, wait=0.05)
        assert gui.posted == [(123, 0x10, 0, 0)]
        assert res["closed"] is True
        assert res["title"] == "Doc" and res["pid"] == 42
        assert res["state"]["title"] == "Doc"

    def test_close_still_open(self, monkeypatch):
        gui = _install_world(
            monkeypatch, {123: {"title": "Doc *", "cls": "Notepad", "pid": 42, "rect": (10, 20, 810, 620)}}
        )
        gui.close_on_post = False
        res = desktop.close_window(123, wait=0.05)
        assert res["closed"] is False
        assert res["state"]["title"] == "Doc *"
        assert gui.posted == [(123, 0x10, 0, 0)]


class TestDesktopLaunch:
    def _fake_run(self, stdout=b"4242\n", stderr=b"", returncode=0, exc=None):
        def run(*args, **kwargs):
            if exc:
                raise exc
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

        return run

    def test_launch_waits_for_pid_window(self, monkeypatch):
        _install_world(
            monkeypatch,
            {77: {"title": "Untitled - Notepad", "cls": "Notepad", "pid": 4242, "rect": (10, 20, 810, 620)}},
        )
        calls = {"n": 0}
        win = desktop.WindowInfo(handle=77, title="Untitled - Notepad", rect=(10, 20, 810, 620), visible=True, pid=4242)

        def enum():
            calls["n"] += 1
            return [] if calls["n"] == 1 else [win]

        monkeypatch.setattr(desktop, "enumerate_windows", enum)
        seen = {}

        def run(*args, **kwargs):
            seen["cmd"] = args[0]
            return SimpleNamespace(returncode=0, stdout=b"4242\r\n", stderr=b"")

        monkeypatch.setattr(subprocess, "run", run)
        res = desktop.launch_app("notepad", "/a")
        assert res["pid"] == 4242 and res["handle"] == 77
        assert res["error"] is None
        assert res["state"]["title"] == "Untitled - Notepad"
        cmd = " ".join(seen["cmd"])
        assert "Start-Process 'notepad'" in cmd and "-ArgumentList '/a'" in cmd and "-PassThru" in cmd

    def test_launch_falls_back_to_new_window(self, monkeypatch):
        _install_world(monkeypatch, {88: {"title": "New Window", "cls": "App", "pid": 999, "rect": (0, 0, 100, 100)}})
        calls = {"n": 0}
        win = desktop.WindowInfo(handle=88, title="New Window", rect=(0, 0, 100, 100), visible=True, pid=999)

        def enum():
            calls["n"] += 1
            return [] if calls["n"] == 1 else [win]

        monkeypatch.setattr(desktop, "enumerate_windows", enum)
        monkeypatch.setattr(subprocess, "run", self._fake_run(stdout=b"777\n"))
        res = desktop.launch_app("weirdapp")
        assert res["pid"] == 777 and res["handle"] == 88
        assert res["state"]["title"] == "New Window"

    def test_launch_timeout(self, monkeypatch):
        _install_world(monkeypatch, {})
        monkeypatch.setattr(desktop, "enumerate_windows", lambda: [])
        monkeypatch.setattr(subprocess, "run", self._fake_run(stdout=b"55\n"))
        res = desktop.launch_app("slowapp", wait=0.05)
        assert res["pid"] == 55 and res["handle"] == 0 and res["state"] is None
        assert "no window appeared within 0.05s" in res["error"]

    def test_launch_failure_and_exception(self, monkeypatch):
        _install_world(monkeypatch, {})
        monkeypatch.setattr(desktop, "enumerate_windows", lambda: [])
        monkeypatch.setattr(subprocess, "run", self._fake_run(returncode=1, stderr=b"cannot find\r\n"))
        res = desktop.launch_app("nope")
        assert res["pid"] == 0 and res["error"] == "cannot find"
        monkeypatch.setattr(subprocess, "run", self._fake_run(exc=OSError("ps missing")))
        res = desktop.launch_app("nope")
        assert "ps missing" in res["error"]
