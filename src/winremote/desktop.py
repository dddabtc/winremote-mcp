"""Win32 desktop interactions — screenshots, window enumeration, UI elements."""

from __future__ import annotations

import base64
import ctypes
import io
import locale
from dataclasses import dataclass
from typing import Optional

try:
    import pyautogui

    PYAUTOGUI_IMPORT_ERROR: Exception | None = None
except Exception as e:  # pragma: no cover - environment-specific import failure
    pyautogui = None
    PYAUTOGUI_IMPORT_ERROR = e

# Win32 imports (will fail on non-Windows — caught at tool level)
try:
    import win32api  # noqa: F401
    import win32clipboard
    import win32con
    import win32gui
    import win32process

    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

from PIL import ImageGrab

from winremote import uia

# Enable DPI awareness so screenshots capture native resolution (e.g. 4K)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_pyautogui() -> None:
    if pyautogui is None:
        detail = f" ({PYAUTOGUI_IMPORT_ERROR})" if PYAUTOGUI_IMPORT_ERROR else ""
        raise RuntimeError("pyautogui is unavailable; desktop control requires an interactive GUI session" + detail)


def _tobool(v: bool | str) -> bool:
    """Handle MCP's bool-as-string quirk."""
    if isinstance(v, bool):
        return v
    return str(v).lower() in ("true", "1", "yes")


def _get_system_language() -> str:
    """Return current Windows display language."""
    try:
        return locale.getdefaultlocale()[0] or "en_US"
    except Exception:
        return "en_US"


# ---------------------------------------------------------------------------
# Window info
# ---------------------------------------------------------------------------


@dataclass
class WindowInfo:
    handle: int
    title: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom
    visible: bool
    pid: int = 0

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]


def enumerate_windows() -> list[WindowInfo]:
    """List all visible top-level windows."""
    if not HAS_WIN32:
        raise RuntimeError("pywin32 not installed — run `pip install pywin32`")
    results: list[WindowInfo] = []

    def _cb(hwnd: int, _extra: None) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return True
        rect = win32gui.GetWindowRect(hwnd)
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            pid = 0
        results.append(WindowInfo(handle=hwnd, title=title, rect=rect, visible=True, pid=pid))
        return True

    win32gui.EnumWindows(_cb, None)
    return results


def get_interactive_elements() -> list[dict]:
    """Simplified accessibility tree — enumerate child windows with class/text."""
    if not HAS_WIN32:
        raise RuntimeError("pywin32 not installed — run `pip install pywin32`")
    fg = win32gui.GetForegroundWindow()
    if not fg:
        return []
    elements: list[dict] = []
    idx = [0]

    def _cb(hwnd: int, _extra: None) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        cls = win32gui.GetClassName(hwnd)
        text = win32gui.GetWindowText(hwnd)
        try:
            rect = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        idx[0] += 1
        elements.append(
            {
                "index": idx[0],
                "class": cls,
                "text": text,
                "rect": {"left": rect[0], "top": rect[1], "right": rect[2], "bottom": rect[3]},
            }
        )
        return True

    try:
        win32gui.EnumChildWindows(fg, _cb, None)
    except Exception:
        pass
    return elements


# ---------------------------------------------------------------------------
# Screenshot
# ---------------------------------------------------------------------------


def _get_monitor_bbox(monitor: int) -> tuple[int, int, int, int] | None:
    """Get bounding box for a specific monitor (1-indexed). Returns None for all monitors."""
    if monitor <= 0:
        return None  # all monitors
    try:
        if HAS_WIN32:
            monitors = win32api.EnumDisplayMonitors()
            if monitor <= len(monitors):
                _hmon, _hdc, rect = monitors[monitor - 1]
                return (rect[0], rect[1], rect[2], rect[3])
            raise IndexError(f"Monitor {monitor} not found (have {len(monitors)})")
        else:
            raise RuntimeError("pywin32 needed for specific monitor selection")
    except Exception:
        raise


def take_screenshot(quality: int = 75, max_width: int = 0, monitor: int = 0) -> str:
    """Capture screen, return base64 JPEG. Resizes if wider than max_width.

    Args:
        quality: JPEG quality 1-100.
        max_width: Max width in pixels. 0=no resize (native resolution).
        monitor: 0=all monitors, 1/2/3=specific monitor.
    """
    if monitor == 0:
        img = ImageGrab.grab(all_screens=True)
    else:
        bbox = _get_monitor_bbox(monitor)
        img = ImageGrab.grab(bbox=bbox)
    # Resize if needed
    if max_width > 0 and img.width > max_width:
        ratio = max_width / img.width
        new_height = int(img.height * ratio)
        img = img.resize((max_width, new_height), resample=3)  # LANCZOS
    # Convert to JPEG
    if img.mode in ("RGBA", "LA"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------------------
# Window management
# ---------------------------------------------------------------------------


def focus_window(title: Optional[str] = None, handle: Optional[int] = None) -> str:
    """Bring a window to the foreground. Fuzzy-match title if provided."""
    if not HAS_WIN32:
        return "Error: pywin32 not installed — run `pip install pywin32`"

    hwnd = None
    if handle:
        hwnd = handle
    elif title:
        from thefuzz import fuzz

        best_score = 0
        for w in enumerate_windows():
            score = fuzz.partial_ratio(title.lower(), w.title.lower())
            if score > best_score:
                best_score = score
                hwnd = w.handle
        if best_score < 50:
            return f"No window matching '{title}' (best score {best_score})"

    if not hwnd:
        return "No window found"

    try:
        # Restore if minimized
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
        return f"Focused window handle={hwnd} title='{win32gui.GetWindowText(hwnd)}'"
    except Exception as e:
        return f"Failed to focus: {e}"


def minimize_all() -> str:
    """Win+D — show desktop."""
    try:
        _require_pyautogui()
        pyautogui.hotkey("win", "d")
        return "Minimized all windows"
    except Exception as e:
        return f"Failed: {e}"


def launch_app(name: str, args: str = "") -> str:
    """Launch application via PowerShell Start-Process."""
    import subprocess

    try:
        safe_name = name.replace("'", "''")
        cmd = f"Start-Process '{safe_name}'"
        if args:
            safe_args = args.replace("'", "''")
            cmd += f" -ArgumentList '{safe_args}'"
        subprocess.run(["powershell", "-NoProfile", "-Command", cmd], timeout=10, capture_output=True)
        return f"Launched {name}"
    except Exception as e:
        return f"Failed to launch {name}: {e}"


def resize_window(handle: int, width: int, height: int) -> str:
    """Resize a window by handle."""
    if not HAS_WIN32:
        return "Error: pywin32 not installed — run `pip install pywin32`"
    try:
        rect = win32gui.GetWindowRect(handle)
        win32gui.MoveWindow(handle, rect[0], rect[1], width, height, True)
        return f"Resized {handle} to {width}x{height}"
    except Exception as e:
        return f"Failed: {e}"


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------


def get_clipboard() -> str:
    if not HAS_WIN32:
        return "Error: pywin32 not installed — run `pip install pywin32`"
    try:
        win32clipboard.OpenClipboard()
        data = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        win32clipboard.CloseClipboard()
        return data
    except Exception as e:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass
        return f"Error: {e}"


def set_clipboard(text: str) -> str:
    if not HAS_WIN32:
        return "Error: pywin32 not installed — run `pip install pywin32`"
    try:
        win32clipboard.OpenClipboard()
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
        win32clipboard.CloseClipboard()
        return "Clipboard set"
    except Exception as e:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass
        return f"Error: {e}"


# ---------------------------------------------------------------------------
# Lock screen
# ---------------------------------------------------------------------------


def lock_screen() -> str:
    try:
        ctypes.windll.user32.LockWorkStation()
        return "Screen locked"
    except Exception as e:
        return f"Failed: {e}"


# ---------------------------------------------------------------------------
# Toast notification
# ---------------------------------------------------------------------------


def show_notification(title: str, message: str) -> str:
    """Show a Windows toast notification via PowerShell."""
    import subprocess
    from xml.sax.saxutils import escape as xml_escape

    safe_title = xml_escape(title)
    safe_message = xml_escape(message)

    ps = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$template = @"
<toast>
  <visual><binding template="ToastGeneric">
    <text>{safe_title}</text>
    <text>{safe_message}</text>
  </binding></visual>
</toast>
"@
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($template)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("winremote-mcp").Show($toast)
"""
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=10, capture_output=True)
        return "Notification shown"
    except Exception as e:
        return f"Failed: {e}"


# ---------------------------------------------------------------------------
# UI element hit-test (UI Automation with Win32 fallback)
# ---------------------------------------------------------------------------


def _rect_dict(rect: object) -> dict | None:
    """Convert a Win32 (left, top, right, bottom) rectangle to the dict form."""
    try:
        left, top, right, bottom = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    except Exception:
        return None
    return {"x": left, "y": top, "width": max(0, right - left), "height": max(0, bottom - top)}


def _win32_window_info(hwnd: int) -> dict:
    """Best-effort Win32 description of a window handle."""
    info = {"hwnd": int(hwnd), "class_name": "", "name": "", "rect": None, "process_id": 0}
    try:
        info["class_name"] = str(win32gui.GetClassName(hwnd))
    except Exception:
        pass
    try:
        info["name"] = str(win32gui.GetWindowText(hwnd))
    except Exception:
        pass
    try:
        info["rect"] = _rect_dict(win32gui.GetWindowRect(hwnd))
    except Exception:
        pass
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        info["process_id"] = int(pid or 0)
    except Exception:
        pass
    return info


def _win32_element_at(x: int, y: int) -> dict:
    """Win32 fallback for hit_test(): describe the window/control under a point."""
    info = {
        "source": "win32",
        "name": "",
        "control_type": "",
        "control_type_id": 0,
        "localized_type": "",
        "class_name": "",
        "automation_id": "",
        "help_text": "",
        "accelerator_key": "",
        "enabled": None,
        "offscreen": False,
        "process_id": 0,
        "hwnd": 0,
        "rect": None,
        "window": None,
        "ancestors": [],
        "note": None,
    }
    if not HAS_WIN32:
        return info
    try:
        hwnd = int(win32gui.WindowFromPoint((int(x), int(y))))
    except Exception:
        return info
    if not hwnd:
        return info
    own = _win32_window_info(hwnd)
    info["hwnd"] = own["hwnd"]
    info["class_name"] = own["class_name"]
    info["name"] = own["name"]
    info["rect"] = own["rect"]
    info["process_id"] = own["process_id"]
    try:
        info["enabled"] = bool(win32gui.IsWindowEnabled(hwnd))
    except Exception:
        pass
    current = hwnd
    for _ in range(8):
        try:
            parent = int(win32gui.GetParent(current))
        except Exception:
            break
        if not parent or parent == current:
            break
        info["ancestors"].append(_win32_window_info(parent))
        current = parent
    top = info["ancestors"][-1] if info["ancestors"] else own
    info["window"] = {"hwnd": top["hwnd"], "title": top["name"], "class_name": top["class_name"]}
    return info


def _fill_window_from_hwnd(info: dict) -> dict:
    """Resolve the owning top-level window via Win32 when UIA had no Window ancestor."""
    if info.get("window") is not None or not HAS_WIN32 or not info.get("hwnd"):
        return info
    hwnd = int(info["hwnd"])
    try:
        root = int(win32gui.GetAncestor(hwnd, 2))  # GA_ROOT
    except Exception:
        root = 0
    if root and root != hwnd:
        win = _win32_window_info(root)
        if win["name"] or win["class_name"]:
            info["window"] = {"hwnd": win["hwnd"], "title": win["name"], "class_name": win["class_name"]}
    return info


def hit_test(x: int, y: int, timeout: float = 5.0) -> dict:
    """Describe the UI element at screen point (x, y).

    Tries UI Automation first (``winremote.uia``; bounded by *timeout* so a hung
    application cannot block the caller), then falls back to a plain Win32
    window hit-test. ``source`` in the result is ``"uia"``, ``"win32"`` or
    ``"none"``; when UIA was skipped, ``note`` carries the reason.
    """
    note = None
    info = None
    try:
        info = uia.hit_test(int(x), int(y), timeout=timeout)
    except Exception as exc:
        note = f"{type(exc).__name__}: {exc}"
    else:
        if info is None:
            note = uia.last_error() or "UIA unavailable"
    if info is not None:
        info.setdefault("source", "uia")
        info.setdefault("note", None)
        return _fill_window_from_hwnd(info)
    fallback = _win32_element_at(x, y)
    fallback["note"] = note
    return fallback
