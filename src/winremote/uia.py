"""Minimal Windows UI Automation client built directly on comtypes + UIAutomationCore.

Only what ``HitTest`` needs is implemented: hit-testing the element at a screen
point (``ElementFromPoint``) and walking a short ancestor chain with the
Control View walker. No third-party UIA wrapper is used; ``comtypes`` generates
the bindings from ``UIAutomationCore.dll`` on first use.
"""

from __future__ import annotations

import gc
import threading

_LOCK = threading.Lock()
_LOADED = False
_LOAD_ERROR: str | None = None
_COMTOYPES: object | None = None
_UIA: object | None = None
_CONTROL_TYPES: dict[int, str] = {}
_LAST_ERROR: str | None = None
_MAX_ANCESTORS = 8


def _load() -> tuple[object | None, object | None, dict[int, str]]:
    """Import comtypes + the UIAutomationCore type library once per process."""
    global _LOADED, _LOAD_ERROR, _COMTOYPES, _UIA, _CONTROL_TYPES
    if _LOADED:
        return _COMTOYPES, _UIA, _CONTROL_TYPES
    with _LOCK:
        if _LOADED:
            return _COMTOYPES, _UIA, _CONTROL_TYPES
        try:
            import comtypes
            import comtypes.client

            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia_client
        except Exception as exc:  # pragma: no cover - Windows only path
            _LOAD_ERROR = f"{type(exc).__name__}: {exc}"
            _LOADED = True
            return None, None, {}
        control_types: dict[int, str] = {}
        for attr in dir(uia_client):
            if attr.startswith("UIA_") and attr.endswith("ControlTypeId"):
                try:
                    control_types[int(getattr(uia_client, attr))] = attr[len("UIA_") : -len("ControlTypeId")]
                except (TypeError, ValueError):
                    continue
        _COMTOYPES = comtypes
        _UIA = uia_client
        _CONTROL_TYPES = control_types
        _LOADED = True
        return _COMTOYPES, _UIA, _CONTROL_TYPES


def is_available() -> bool:
    """Return True when comtypes and UIAutomationCore can be loaded."""
    comtypes_mod, uia_mod, _ = _load()
    return comtypes_mod is not None and uia_mod is not None


def last_error() -> str | None:
    """Reason of the most recent failed hit-test attempt, if any."""
    return _LAST_ERROR


def _prop(element: object, name: str, default: object = None) -> object:
    try:
        return getattr(element, name)
    except Exception:
        return default


def _int_or_zero(value: object) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _is_null(pointer: object) -> bool:
    """True for None or a NULL COM pointer (comtypes NULL pointers are falsy)."""
    if pointer is None:
        return True
    try:
        return not pointer
    except Exception:
        return False


def _bounding_rect(element: object) -> dict | None:
    rect = _prop(element, "CurrentBoundingRectangle")
    if rect is None:
        return None
    try:
        left = int(rect.left)
        top = int(rect.top)
        right = int(rect.right)
        bottom = int(rect.bottom)
    except Exception:
        return None
    return {"x": left, "y": top, "width": max(0, right - left), "height": max(0, bottom - top)}


def _describe_element(element: object, control_types: dict[int, str]) -> dict:
    """Read the UIA properties we report for one element."""
    control_type_id = _int_or_zero(_prop(element, "CurrentControlType"))
    return {
        "source": "uia",
        "name": str(_prop(element, "CurrentName") or ""),
        "control_type": control_types.get(control_type_id, f"ControlType{control_type_id}" if control_type_id else ""),
        "control_type_id": control_type_id,
        "localized_type": str(_prop(element, "CurrentLocalizedControlType") or ""),
        "class_name": str(_prop(element, "CurrentClassName") or ""),
        "automation_id": str(_prop(element, "CurrentAutomationId") or ""),
        "help_text": str(_prop(element, "CurrentHelpText") or ""),
        "accelerator_key": str(_prop(element, "CurrentAcceleratorKey") or ""),
        "enabled": bool(_prop(element, "CurrentIsEnabled")),
        "offscreen": bool(_prop(element, "CurrentIsOffscreen")),
        "process_id": _int_or_zero(_prop(element, "CurrentProcessId")),
        "hwnd": _int_or_zero(_prop(element, "CurrentNativeWindowHandle")),
        "rect": _bounding_rect(element),
        "window": None,
        "ancestors": [],
    }


def _ancestor_brief(info: dict) -> dict:
    return {
        "name": info["name"],
        "control_type": info["control_type"],
        "localized_type": info["localized_type"],
        "class_name": info["class_name"],
        "automation_id": info["automation_id"],
        "hwnd": info["hwnd"],
        "rect": info["rect"],
    }


def _probe(x: int, y: int, comtypes_mod: object, uia_mod: object, control_types: dict[int, str]) -> dict | None:
    """Do the actual UIA lookup; all COM pointers live (and die) in this frame."""
    automation = comtypes_mod.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
    element = automation.ElementFromPoint(uia_mod.tagPOINT(int(x), int(y)))
    if _is_null(element):
        return None
    info = _describe_element(element, control_types)
    window = None
    if info["control_type"] == "Window":
        window = {"hwnd": info["hwnd"], "title": info["name"], "class_name": info["class_name"]}
    current = element
    while window is None and current is not None:
        if len(info["ancestors"]) >= _MAX_ANCESTORS:
            break
        try:
            parent = automation.ControlViewWalker.GetParentElement(current)
        except Exception:
            break
        if _is_null(parent):
            break
        parent_info = _describe_element(parent, control_types)
        info["ancestors"].append(_ancestor_brief(parent_info))
        if parent_info["control_type"] == "Window":
            window = {
                "hwnd": parent_info["hwnd"],
                "title": parent_info["name"],
                "class_name": parent_info["class_name"],
            }
            break
        current = parent
    info["window"] = window
    return info


def _hit_test(x: int, y: int) -> dict | None:
    """Element info at screen point (x, y) using UIA; runs on the worker thread."""
    comtypes_mod, uia_mod, control_types = _load()
    if comtypes_mod is None or uia_mod is None:
        raise RuntimeError(_LOAD_ERROR or "comtypes/UIAutomationCore unavailable")
    co_initialized = False
    try:
        comtypes_mod.CoInitializeEx(comtypes_mod.COINIT_MULTITHREADED)
        co_initialized = True
    except Exception:
        # Thread already has a COM apartment (e.g. STA) — reuse it.
        pass
    try:
        return _probe(x, y, comtypes_mod, uia_mod, control_types)
    finally:
        if co_initialized:
            # Release the COM objects (and any reference cycles) _probe created
            # before uninitializing: releasing them after CoUninitialize unloaded
            # uiautomationcore.dll crashes the process with 0xC0000005.
            gc.collect()
            try:
                comtypes_mod.CoUninitialize()
            except Exception:
                pass


def hit_test(x: int, y: int, timeout: float = 5.0) -> dict | None:
    """Return info about the UIA element at screen point (x, y), or None.

    The COM/UIA calls run in a short-lived daemon thread, so a hung application
    cannot block the caller longer than *timeout* seconds. Check
    :func:`last_error` for the reason when None is returned.
    """
    global _LAST_ERROR
    _LAST_ERROR = None
    result: dict[str, object] = {}

    def _run() -> None:
        try:
            result["info"] = _hit_test(x, y)
        except Exception as exc:
            result["error"] = exc

    worker = threading.Thread(target=_run, name="winremote-uia-hittest", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        _LAST_ERROR = f"UIA hit-test timed out after {timeout:g}s"
        return None
    if "error" in result:
        exc = result["error"]
        _LAST_ERROR = f"{type(exc).__name__}: {exc}"
        return None
    info = result.get("info")
    if info is None:
        _LAST_ERROR = "no UIA element at point"
        return None
    return info  # type: ignore[return-value]
