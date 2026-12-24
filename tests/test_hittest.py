"""Unit tests for HitTest (UIA via comtypes, Win32 fallback) and Click element reporting."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import winremote.desktop as desktop
import winremote.uia as uia


def _call_tool(tool_name, **kwargs):
    from winremote.__main__ import _get_registered_tools

    return _get_registered_tools()[tool_name].fn(**kwargs)


class _NullPointer:
    def __bool__(self):
        return False


class _FakeElement:
    def __init__(self, **props):
        for key, value in props.items():
            setattr(self, key, value)


def _element(
    name="",
    control_type=50000,
    *,
    localized="",
    class_name="",
    automation_id="",
    help_text="",
    accelerator_key="",
    enabled=1,
    offscreen=0,
    process_id=4321,
    hwnd=0,
    rect=(100, 100, 180, 130),
):
    props = {
        "CurrentName": name,
        "CurrentControlType": control_type,
        "CurrentLocalizedControlType": localized,
        "CurrentClassName": class_name,
        "CurrentAutomationId": automation_id,
        "CurrentHelpText": help_text,
        "CurrentAcceleratorKey": accelerator_key,
        "CurrentIsEnabled": enabled,
        "CurrentIsOffscreen": offscreen,
        "CurrentProcessId": process_id,
        "CurrentNativeWindowHandle": hwnd,
    }
    if rect is not None:
        props["CurrentBoundingRectangle"] = SimpleNamespace(left=rect[0], top=rect[1], right=rect[2], bottom=rect[3])
    return _FakeElement(**props)


class _FakeWalker:
    def __init__(self, parents):
        self._parents = parents

    def GetParentElement(self, element):
        return self._parents.get(id(element), _NullPointer())


class _FakeAutomation:
    def __init__(self, element, parents):
        self.element = element
        self.point = None
        self.ControlViewWalker = _FakeWalker(parents)

    def ElementFromPoint(self, point):
        self.point = point
        return self.element


def _patch_uia(monkeypatch, element, parents=None, control_types=None):
    parents = parents or {}
    automation = _FakeAutomation(element, parents)
    created = {}

    def create_object(clsid, interface=None):
        created["args"] = (clsid, interface)
        return automation

    fake_comtypes = SimpleNamespace(
        COINIT_MULTITHREADED=0,
        CoInitializeEx=lambda flags: None,
        CoUninitialize=lambda: None,
        client=SimpleNamespace(CreateObject=create_object),
    )
    fake_uia = SimpleNamespace(
        CUIAutomation=object(),
        IUIAutomation=object(),
        tagPOINT=lambda x, y: (x, y),
    )
    ctypes_map = control_types or {50000: "Button", 50004: "Edit", 50032: "Window", 50033: "Pane"}
    monkeypatch.setattr(uia, "_load", lambda: (fake_comtypes, fake_uia, ctypes_map))
    return automation, created


class TestUiaHelpers:
    def test_is_null(self):
        assert uia._is_null(None) is True
        assert uia._is_null(_NullPointer()) is True
        assert uia._is_null(object()) is False

    def test_bounding_rect(self):
        element = _element(rect=(10, 20, 110, 70))
        assert uia._bounding_rect(element) == {"x": 10, "y": 20, "width": 100, "height": 50}
        assert uia._bounding_rect(_FakeElement()) is None
        bad = _FakeElement(CurrentBoundingRectangle=SimpleNamespace(left="bad"))
        assert uia._bounding_rect(bad) is None

    def test_describe_element_reads_properties(self):
        element = _element(
            "OK",
            50000,
            localized="кнопка",
            class_name="Button",
            automation_id="okBtn",
            help_text="Confirm",
            accelerator_key="Alt+O",
            enabled=1,
            offscreen=0,
            hwnd=77,
            rect=(1, 2, 11, 22),
        )
        info = uia._describe_element(element, {50000: "Button"})
        assert info["name"] == "OK"
        assert info["control_type"] == "Button"
        assert info["control_type_id"] == 50000
        assert info["localized_type"] == "кнопка"
        assert info["class_name"] == "Button"
        assert info["automation_id"] == "okBtn"
        assert info["help_text"] == "Confirm"
        assert info["accelerator_key"] == "Alt+O"
        assert info["enabled"] is True
        assert info["offscreen"] is False
        assert info["hwnd"] == 77
        assert info["rect"] == {"x": 1, "y": 2, "width": 10, "height": 20}
        assert info["window"] is None
        assert info["ancestors"] == []

    def test_describe_element_defaults_for_missing_properties(self):
        info = uia._describe_element(_FakeElement(), {50000: "Button"})
        assert info["name"] == ""
        assert info["control_type"] == ""
        assert info["enabled"] is False
        assert info["hwnd"] == 0
        assert info["process_id"] == 0
        assert info["rect"] is None

    def test_unknown_control_type_uses_numeric_fallback(self):
        info = uia._describe_element(_element("x", 99999), {50000: "Button"})
        assert info["control_type"] == "ControlType99999"


class TestUiaHitTest:
    def test_element_and_window_ancestor(self, monkeypatch):
        button = _element(
            "OK", 50000, localized="кнопка", class_name="Button", automation_id="okBtn", help_text="Confirm"
        )
        dialog = _element("Dialog", 50032, localized="окно", class_name="#32770", hwnd=123, rect=(50, 50, 350, 250))
        pane = _element("Desktop 1", 50033, class_name="#32769", hwnd=1, rect=(0, 0, 1280, 800))
        automation, created = _patch_uia(monkeypatch, button, {id(button): dialog, id(dialog): pane})

        info = uia.hit_test(150, 115)

        assert automation.point == (150, 115)
        assert created["args"][1] is not None
        assert info is not None
        assert info["source"] == "uia"
        assert info["name"] == "OK"
        assert info["control_type"] == "Button"
        assert info["localized_type"] == "кнопка"
        assert info["automation_id"] == "okBtn"
        assert info["help_text"] == "Confirm"
        assert info["enabled"] is True
        assert info["offscreen"] is False
        assert info["process_id"] == 4321
        assert info["rect"] == {"x": 100, "y": 100, "width": 80, "height": 30}
        assert info["window"] == {"hwnd": 123, "title": "Dialog", "class_name": "#32770"}
        assert [ancestor["name"] for ancestor in info["ancestors"]] == ["Dialog"]
        assert uia.last_error() is None

    def test_window_element_has_no_ancestors(self, monkeypatch):
        dialog = _element("Dialog", 50032, class_name="#32770", hwnd=123)
        _patch_uia(monkeypatch, dialog)
        info = uia.hit_test(10, 10)
        assert info is not None
        assert info["control_type"] == "Window"
        assert info["window"] == {"hwnd": 123, "title": "Dialog", "class_name": "#32770"}
        assert info["ancestors"] == []

    def test_sta_thread_is_reused(self, monkeypatch):
        button = _element("OK", 50000)
        _patch_uia(monkeypatch, button)
        comtypes_mod = uia._load()[0]

        def fail_coinits(flags):
            raise OSError("RPC_E_CHANGED_MODE")

        comtypes_mod.CoInitializeEx = fail_coinits
        uninit = MagicMock()
        comtypes_mod.CoUninitialize = uninit

        info = uia.hit_test(10, 10)
        assert info is not None
        assert info["name"] == "OK"
        assert uninit.call_count == 0

    def test_available_and_load_failure(self, monkeypatch):
        _patch_uia(monkeypatch, _element("x"))
        assert uia.is_available() is True

        monkeypatch.setattr(uia, "_load", lambda: (None, None, {}))
        assert uia.is_available() is False
        assert uia.hit_test(10, 10) is None
        assert "comtypes" in (uia.last_error() or "")

    def test_timeout_returns_none(self, monkeypatch):
        def slow_hit_test(x, y):
            time.sleep(0.3)
            return {"name": "late"}

        monkeypatch.setattr(uia, "_hit_test", slow_hit_test)
        assert uia.hit_test(10, 10, timeout=0.05) is None
        assert "timed out" in (uia.last_error() or "")


class TestDesktopHitTest:
    def test_uia_result_passed_through(self, monkeypatch):
        info = {"source": "uia", "name": "OK", "window": None, "hwnd": 0, "ancestors": []}
        monkeypatch.setattr(uia, "hit_test", lambda x, y, timeout=5.0: info)
        result = desktop.hit_test(10, 20)
        assert result is info
        assert result["note"] is None

    def test_window_resolved_via_win32_when_uia_has_none(self, monkeypatch):
        info = {"source": "uia", "name": "OK", "hwnd": 200, "window": None, "ancestors": []}
        monkeypatch.setattr(uia, "hit_test", lambda x, y, timeout=5.0: info)
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        fake_gui = SimpleNamespace(
            GetAncestor=lambda hwnd, flag: 100,
            GetClassName=lambda hwnd: "Notepad",
            GetWindowText=lambda hwnd: "Untitled - Notepad",
            GetWindowRect=lambda hwnd: (0, 0, 100, 50),
        )
        monkeypatch.setattr(desktop, "win32gui", fake_gui)
        monkeypatch.setattr(desktop, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 777)))
        result = desktop.hit_test(10, 20)
        assert result["window"] == {"hwnd": 100, "title": "Untitled - Notepad", "class_name": "Notepad"}

    def test_uia_none_falls_back_to_win32(self, monkeypatch):
        monkeypatch.setattr(uia, "hit_test", lambda x, y, timeout=5.0: None)
        monkeypatch.setattr(uia, "last_error", lambda: "UIA hit-test timed out after 1s")
        seen = {}

        def fake_win32(x, y):
            seen["args"] = (x, y)
            return {"source": "win32", "name": "Edit"}

        monkeypatch.setattr(desktop, "_win32_element_at", fake_win32)
        result = desktop.hit_test(10, 20, timeout=1.0)
        assert seen["args"] == (10, 20)
        assert result["source"] == "win32"
        assert result["note"] == "UIA hit-test timed out after 1s"

    def test_uia_exception_falls_back(self, monkeypatch):
        def boom(x, y, timeout=5.0):
            raise RuntimeError("COM exploded")

        monkeypatch.setattr(uia, "hit_test", boom)
        monkeypatch.setattr(desktop, "_win32_element_at", lambda x, y: {"source": "win32", "name": ""})
        result = desktop.hit_test(10, 20)
        assert result["source"] == "win32"
        assert "COM exploded" in result["note"]


class TestWin32Fallback:
    def test_element_and_parent_chain(self, monkeypatch):
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        names = {200: "Edit", 100: "Notepad"}
        texts = {200: "hello", 100: "Untitled - Notepad"}
        rects = {200: (10, 20, 210, 70), 100: (0, 0, 500, 300)}
        fake_gui = SimpleNamespace(
            WindowFromPoint=lambda pt: 200,
            GetClassName=lambda hwnd: names.get(hwnd, ""),
            GetWindowText=lambda hwnd: texts.get(hwnd, ""),
            GetWindowRect=lambda hwnd: rects.get(hwnd, (0, 0, 0, 0)),
            IsWindowEnabled=lambda hwnd: 1,
            GetParent=lambda hwnd: {200: 100}.get(hwnd, 0),
        )
        monkeypatch.setattr(desktop, "win32gui", fake_gui)
        monkeypatch.setattr(desktop, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (5, 777)))

        info = desktop._win32_element_at(100, 40)
        assert info["source"] == "win32"
        assert info["name"] == "hello"
        assert info["class_name"] == "Edit"
        assert info["hwnd"] == 200
        assert info["enabled"] is True
        assert info["rect"] == {"x": 10, "y": 20, "width": 200, "height": 50}
        assert info["window"] == {"hwnd": 100, "title": "Untitled - Notepad", "class_name": "Notepad"}
        assert [ancestor["hwnd"] for ancestor in info["ancestors"]] == [100]

    def test_no_win32_returns_empty_info(self, monkeypatch):
        monkeypatch.setattr(desktop, "HAS_WIN32", False)
        info = desktop._win32_element_at(1, 2)
        assert info["source"] == "win32"
        assert info["hwnd"] == 0
        assert info["window"] is None


class TestHitTestTool:
    _INFO = {
        "source": "uia",
        "name": "OK",
        "control_type": "Button",
        "localized_type": "кнопка",
        "class_name": "Button",
        "automation_id": "okBtn",
        "help_text": "Confirm",
        "accelerator_key": "",
        "enabled": True,
        "offscreen": False,
        "process_id": 4321,
        "hwnd": 0,
        "rect": {"x": 100, "y": 100, "width": 80, "height": 30},
        "window": {"hwnd": 123, "title": "Dialog", "class_name": "#32770"},
        "ancestors": [
            {
                "name": "Dialog",
                "control_type": "Window",
                "localized_type": "окно",
                "class_name": "#32770",
                "automation_id": "",
                "hwnd": 123,
                "rect": {"x": 50, "y": 50, "width": 300, "height": 200},
            }
        ],
        "note": None,
    }

    def test_formats_uia_element(self, monkeypatch):
        calls = []

        def fake_hit_test(x, y, timeout=5.0):
            calls.append((x, y, timeout))
            return dict(self._INFO)

        monkeypatch.setattr(desktop, "hit_test", fake_hit_test)
        text = _call_tool("HitTest", x=150, y=115)
        assert calls == [(150, 115, 5.0)]
        assert "**HitTest at (150, 115)**" in text
        assert "element: Button (кнопка) 'OK'" in text
        assert "class: 'Button'" in text
        assert "automation_id: 'okBtn'" in text
        assert "tooltip: 'Confirm'" in text
        assert "rect: x=100 y=100 w=80 h=30  center (140, 115)" in text
        assert "hwnd: 0  pid: 4321  source: uia" in text
        assert "window: 'Dialog' [123] (class #32770)" in text
        assert "[1] Window 'Dialog' (class #32770, hwnd=123)" in text

    def test_formats_win32_fallback_note(self, monkeypatch):
        info = {
            "source": "win32",
            "name": "hello",
            "control_type": "",
            "control_type_id": 0,
            "localized_type": "",
            "class_name": "Edit",
            "automation_id": "",
            "help_text": "",
            "accelerator_key": "",
            "enabled": True,
            "offscreen": False,
            "process_id": 777,
            "hwnd": 200,
            "rect": {"x": 10, "y": 20, "width": 200, "height": 50},
            "window": {"hwnd": 100, "title": "Untitled - Notepad", "class_name": "Notepad"},
            "ancestors": [],
            "note": "UIA hit-test timed out after 5s",
        }
        monkeypatch.setattr(desktop, "hit_test", lambda x, y, timeout=5.0: info)
        text = _call_tool("HitTest", x=100, y=40)
        assert "element: Edit 'hello'" in text
        assert "source: win32" in text
        assert "note: UIA fallback (UIA hit-test timed out after 5s)" in text

    def test_no_element(self, monkeypatch):
        monkeypatch.setattr(desktop, "hit_test", lambda x, y, timeout=5.0: {"source": "none", "note": "boom"})
        text = _call_tool("HitTest", x=1, y=2)
        assert "No element found" in text
        assert "note: boom" in text

    def test_registered_and_enabled_by_default(self):
        from winremote.__main__ import _get_registered_tools
        from winremote.tiers import resolve_enabled_tools

        assert "HitTest" in _get_registered_tools()
        assert "HitTest" in resolve_enabled_tools()


class TestClickReportsElement:
    def test_click_reports_element(self, monkeypatch):
        calls = []

        def fake_hit_test(x, y, timeout=5.0):
            calls.append((x, y, timeout))
            return {
                "source": "uia",
                "name": "OK",
                "control_type": "Button",
                "class_name": "Button",
                "window": {"hwnd": 123, "title": "Dialog", "class_name": "#32770"},
            }

        monkeypatch.setattr(desktop, "hit_test", fake_hit_test)
        result = _call_tool("Click", x=150, y=115)
        assert "Clicked left at (150,115)" in result
        assert "Button 'OK'" in result
        assert "in window 'Dialog' [123]" in result
        assert calls == [(150, 115, 1.0)]

    @pytest.mark.parametrize(
        ("action", "expected"),
        [
            ("click", "Clicked left at (10,20)"),
            ("double", "Double-clicked left at (10,20)"),
            ("hover", "Hovered at (10,20)"),
        ],
    )
    def test_actions_include_element(self, monkeypatch, action, expected):
        info = {"source": "uia", "name": "OK", "control_type": "Button", "window": None}
        monkeypatch.setattr(desktop, "hit_test", lambda x, y, timeout=5.0: info)
        result = _call_tool("Click", x=10, y=20, action=action)
        assert expected in result
        assert "— element: Button 'OK'" in result

    def test_click_without_element_keeps_old_message(self, monkeypatch):
        monkeypatch.setattr(desktop, "hit_test", lambda x, y, timeout=5.0: {"source": "none"})
        result = _call_tool("Click", x=10, y=20)
        assert "Clicked left at (10,20)" in result
        assert "— element:" not in result

    def test_hit_test_failure_keeps_old_message(self, monkeypatch):
        def boom(x, y, timeout=5.0):
            raise RuntimeError("boom")

        monkeypatch.setattr(desktop, "hit_test", boom)
        result = _call_tool("Click", x=10, y=20)
        assert "Clicked left at (10,20)" in result
        assert "— element:" not in result

    def test_click_reports_win32_fallback(self, monkeypatch):
        info = {
            "source": "win32",
            "name": "hello",
            "control_type": "",
            "class_name": "Edit",
            "window": {"hwnd": 100, "title": "Untitled - Notepad", "class_name": "Notepad"},
        }
        monkeypatch.setattr(desktop, "hit_test", lambda x, y, timeout=5.0: info)
        result = _call_tool("Click", x=10, y=20)
        assert "Edit 'hello'" in result
        assert "in window 'Untitled - Notepad' [100]" in result
