"""Unit tests for desktop.focus_window foreground-lock workarounds."""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

WIN32CON = SimpleNamespace(
    SW_RESTORE=9,
    VK_MENU=0x12,
    KEYEVENTF_KEYUP=0x0002,
    HWND_TOPMOST=-1,
    HWND_NOTOPMOST=-2,
    SWP_NOMOVE=0x0002,
    SWP_NOSIZE=0x0001,
    SWP_SHOWWINDOW=0x0040,
)

THREADS = {111: (2, 10), 999: (3, 20)}


class _FakeGui:
    """Fake win32gui whose SetForegroundWindow fails until a workaround unlocks it."""

    TARGET = 111
    OTHER = 999

    def __init__(self, unlock_via=None, iconic=False, topmost_works=True):
        self.fg = self.OTHER
        self.unlock_via = unlock_via  # None | "alt" | "attach" | "never"
        self.topmost_works = topmost_works
        self.alt_pressed = False
        self.attached = set()
        self.iconic = {self.TARGET} if iconic else set()
        self.show_window_calls = []
        self.set_foreground_calls = 0
        self.set_window_pos_calls = []

    def GetForegroundWindow(self):
        return self.fg

    def GetWindowText(self, hwnd):
        return {self.TARGET: "Target Window", self.OTHER: "Other Window"}.get(hwnd, "")

    def IsIconic(self, hwnd):
        return hwnd in self.iconic

    def ShowWindow(self, hwnd, cmd):
        self.show_window_calls.append((hwnd, cmd))
        self.iconic.discard(hwnd)

    def SetForegroundWindow(self, hwnd):
        self.set_foreground_calls += 1
        locked_error = OSError("(0, 'SetForegroundWindow', 'No error message is available')")
        if self.unlock_via == "never":
            raise locked_error
        if self.unlock_via == "alt" and not self.alt_pressed:
            raise locked_error
        if self.unlock_via == "attach" and not self.attached:
            raise locked_error
        self.fg = hwnd

    def BringWindowToTop(self, hwnd):
        pass

    def SetWindowPos(self, hwnd, after, *args):
        if not self.topmost_works:
            raise OSError("SetWindowPos failed")
        self.set_window_pos_calls.append((hwnd, after))


def _focus(gui: _FakeGui, **kwargs):
    """Run desktop.focus_window with win32/ctypes faked for headless Linux."""

    def keybd_event(vk, scan, flags, extra):
        if flags == WIN32CON.KEYEVENTF_KEYUP:
            gui.alt_pressed = True

    def attach_thread_input(current, thread, attach):
        if attach:
            gui.attached.add(thread)
        else:
            gui.attached.discard(thread)
        return 1

    user32 = SimpleNamespace(keybd_event=keybd_event, AttachThreadInput=attach_thread_input)
    kernel32 = SimpleNamespace(GetCurrentThreadId=lambda: 1)
    win32process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: THREADS.get(hwnd, (0, 0)))

    import winremote.desktop as desktop

    with ExitStack() as stack:
        for patcher in (
            patch.object(desktop, "HAS_WIN32", True),
            patch.object(desktop, "win32gui", gui),
            patch.object(desktop, "win32con", WIN32CON),
            patch.object(desktop, "win32process", win32process),
            patch.object(desktop, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=user32, kernel32=kernel32))),
        ):
            stack.enter_context(patcher)
        return desktop.focus_window(**kwargs)


class TestFocusWindowForegroundLock:
    def test_plain_foreground_succeeds(self):
        gui = _FakeGui(unlock_via=None)
        result = _focus(gui, handle=gui.TARGET)
        assert result.startswith(f"Focused window handle={gui.TARGET}")
        assert gui.fg == gui.TARGET
        assert gui.set_foreground_calls == 1

    def test_alt_key_releases_foreground_lock(self):
        gui = _FakeGui(unlock_via="alt")
        result = _focus(gui, handle=gui.TARGET)
        assert result.startswith(f"Focused window handle={gui.TARGET}")
        assert gui.fg == gui.TARGET
        assert gui.alt_pressed is True

    def test_attach_thread_input_when_alt_does_not_help(self):
        gui = _FakeGui(unlock_via="attach")
        result = _focus(gui, handle=gui.TARGET)
        assert result.startswith(f"Focused window handle={gui.TARGET}")
        assert gui.fg == gui.TARGET
        assert gui.attached == set()  # detached again afterwards

    def test_restores_minimized_window_before_focusing(self):
        gui = _FakeGui(unlock_via="alt", iconic=True)
        result = _focus(gui, handle=gui.TARGET)
        assert result.startswith(f"Focused window handle={gui.TARGET}")
        assert gui.show_window_calls == [(gui.TARGET, WIN32CON.SW_RESTORE)]

    def test_topmost_fallback_when_foreground_lock_cannot_be_broken(self):
        gui = _FakeGui(unlock_via="never")
        result = _focus(gui, handle=gui.TARGET)
        assert "Raised window handle=111" in result
        assert gui.set_window_pos_calls == [(gui.TARGET, WIN32CON.HWND_TOPMOST), (gui.TARGET, WIN32CON.HWND_NOTOPMOST)]

    def test_reports_failure_when_all_fallbacks_fail(self):
        gui = _FakeGui(unlock_via="never", topmost_works=False)
        result = _focus(gui, handle=gui.TARGET)
        assert "Failed to bring window handle=111" in result
        assert "foreground is handle=999" in result
