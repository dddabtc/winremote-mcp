"""Unit tests for layout-independent Unicode typing (desktop.type_text)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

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


def _type(fake: _FakeUser32, text: str, **kwargs):
    with patch.object(desktop, "_USER32", fake), patch.object(desktop.time, "sleep"):
        return desktop.type_text(text, **kwargs)


class TestUnicodeTyping:
    def test_latin_and_cyrillic_sent_as_unicode_code_units(self):
        fake = _FakeUser32()
        _type(fake, "Яa")
        events = _events(fake)
        assert len(events) == 4
        for event, code in zip(events[0::2], [ord("Я"), ord("a")]):
            assert event.u.ki.wVk == 0
            assert event.u.ki.wScan == code
            assert event.u.ki.dwFlags == desktop._KEYEVENTF_UNICODE
        for event in events[1::2]:
            assert event.u.ki.dwFlags == desktop._KEYEVENTF_UNICODE | desktop._KEYEVENTF_KEYUP

    def test_astral_character_becomes_surrogate_pair(self):
        fake = _FakeUser32()
        _type(fake, "😀")
        events = _events(fake)
        assert len(events) == 4
        assert [event.u.ki.wScan for event in events[0::2]] == [0xD83D, 0xDE00]
        assert all(event.u.ki.wVk == 0 for event in events)

    def test_newline_and_tab_are_sent_as_virtual_keys(self):
        fake = _FakeUser32()
        _type(fake, "\n\t")
        events = _events(fake)
        assert [(event.u.ki.wVk, event.u.ki.dwFlags) for event in events] == [
            (desktop._VK_RETURN, 0),
            (desktop._VK_RETURN, desktop._KEYEVENTF_KEYUP),
            (desktop._VK_TAB, 0),
            (desktop._VK_TAB, desktop._KEYEVENTF_KEYUP),
        ]

    def test_clear_selects_all_and_deletes(self):
        fake = _FakeUser32()
        _type(fake, "", clear=True)
        events = _events(fake)
        assert [(event.u.ki.wVk, event.u.ki.dwFlags) for event in events] == [
            (desktop._VK_CONTROL, 0),
            (desktop._VK_A, 0),
            (desktop._VK_A, desktop._KEYEVENTF_KEYUP),
            (desktop._VK_CONTROL, desktop._KEYEVENTF_KEYUP),
            (desktop._VK_DELETE, 0),
            (desktop._VK_DELETE, desktop._KEYEVENTF_KEYUP),
        ]

    def test_press_enter_appends_return_key(self):
        fake = _FakeUser32()
        _type(fake, "x", press_enter=True)
        last_batch = fake.calls[-1]
        assert [(event.u.ki.wVk, event.u.ki.dwFlags) for event in last_batch] == [
            (desktop._VK_RETURN, 0),
            (desktop._VK_RETURN, desktop._KEYEVENTF_KEYUP),
        ]

    def test_returns_character_count(self):
        fake = _FakeUser32()
        assert _type(fake, "Привет") == 6


class TestNonWindowsFallback:
    def test_fallback_uses_pyautogui_when_user32_missing(self):
        fake_pyautogui = MagicMock()
        with patch.object(desktop, "_USER32", None), patch.object(desktop, "pyautogui", fake_pyautogui):
            assert desktop.type_text("hello") == 5
        fake_pyautogui.typewrite.assert_called_once_with("hello", interval=0.02)

    def test_fallback_uses_write_for_non_ascii(self):
        fake_pyautogui = MagicMock()
        with patch.object(desktop, "_USER32", None), patch.object(desktop, "pyautogui", fake_pyautogui):
            desktop.type_text("Привет", clear=True, press_enter=True)
        fake_pyautogui.write.assert_called_once_with("Привет")
        fake_pyautogui.hotkey.assert_called_once_with("ctrl", "a")
        fake_pyautogui.press.assert_any_call("enter")
