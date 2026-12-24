"""Unit tests for layout-independent keyboard shortcuts (desktop.hotkey)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import winremote.desktop as desktop


class _FakeUser32:
    """Records SendInput batches instead of touching the real input queue."""

    def __init__(self):
        self.calls = []

    def SendInput(self, count, array, size):
        self.calls.append([array[i] for i in range(count)])
        return count


def _events(fake: _FakeUser32):
    return [event for batch in fake.calls for event in batch]


def _pairs(fake: _FakeUser32):
    return [(event.u.ki.wVk, event.u.ki.dwFlags) for event in _events(fake)]


def _hotkey(fake: _FakeUser32, keys: str):
    with patch.object(desktop, "_USER32", fake):
        return desktop.hotkey(keys)


class TestHotkeySendInput:
    def test_ctrl_c_uses_layout_independent_vks(self):
        fake = _FakeUser32()
        assert _hotkey(fake, "ctrl+c") == ["ctrl", "c"]
        assert _pairs(fake) == [(0x11, 0), (0x43, 0), (0x43, 2), (0x11, 2)]

    def test_ctrl_shift_s(self):
        fake = _FakeUser32()
        assert _hotkey(fake, "ctrl+shift+s") == ["ctrl", "shift", "s"]
        assert _pairs(fake) == [(0x11, 0), (0x10, 0), (0x53, 0), (0x53, 2), (0x10, 2), (0x11, 2)]

    def test_win_r(self):
        fake = _FakeUser32()
        assert _hotkey(fake, "win+r") == ["win", "r"]
        assert _pairs(fake) == [(0x5B, 0), (0x52, 0), (0x52, 2), (0x5B, 2)]

    def test_alt_tab(self):
        fake = _FakeUser32()
        _hotkey(fake, "alt+tab")
        assert _pairs(fake) == [(0x12, 0), (0x09, 0), (0x09, 2), (0x12, 2)]

    def test_named_keys(self):
        cases = {
            "enter": [(0x0D, 0), (0x0D, 2)],
            "esc": [(0x1B, 0), (0x1B, 2)],
            "f5": [(0x74, 0), (0x74, 2)],
            "ctrl+shift+esc": [(0x11, 0), (0x10, 0), (0x1B, 0), (0x1B, 2), (0x10, 2), (0x11, 2)],
        }
        for keys, expected in cases.items():
            fake = _FakeUser32()
            _hotkey(fake, keys)
            assert _pairs(fake) == expected, keys

    def test_tokens_are_case_insensitive(self):
        fake = _FakeUser32()
        assert _hotkey(fake, "CTRL+A") == ["ctrl", "a"]
        assert _pairs(fake) == [(0x11, 0), (0x41, 0), (0x41, 2), (0x11, 2)]

    def test_unknown_key_raises(self):
        fake = _FakeUser32()
        with pytest.raises(ValueError, match="unknown key name"):
            _hotkey(fake, "ctrl+notakey")
        assert fake.calls == []

    def test_invalid_shortcut_raises(self):
        with pytest.raises(ValueError, match="invalid shortcut"):
            _hotkey(_FakeUser32(), "ctrl++")


class TestNonWindowsFallback:
    def test_fallback_uses_pyautogui_when_user32_missing(self):
        fake_pyautogui = MagicMock()
        with patch.object(desktop, "_USER32", None), patch.object(desktop, "pyautogui", fake_pyautogui):
            assert desktop.hotkey("Ctrl+Shift+S") == ["ctrl", "shift", "s"]
        fake_pyautogui.hotkey.assert_called_once_with("ctrl", "shift", "s")


class TestShortcutTool:
    def test_unknown_key_is_reported_as_tool_error(self):
        from fastmcp.exceptions import ToolError

        from winremote.__main__ import _get_registered_tools

        with pytest.raises(ToolError, match="unknown key name"):
            _get_registered_tools()["Shortcut"].fn(keys="ctrl+notakey")
