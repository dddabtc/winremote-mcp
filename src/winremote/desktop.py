"""Win32 desktop interactions — screenshots, window enumeration, UI elements."""

from __future__ import annotations

import base64
import ctypes
import io
import locale
import time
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


def find_window(title: str) -> int:
    """Return the best fuzzy-matched visible window handle for a title, or 0."""
    if not HAS_WIN32 or not title:
        return 0
    from thefuzz import fuzz

    best_score = 0
    hwnd = 0
    for w in enumerate_windows():
        score = fuzz.partial_ratio(title.lower(), w.title.lower())
        if score > best_score:
            best_score = score
            hwnd = w.handle
    return hwnd if best_score >= 50 else 0


def window_state(handle: int) -> dict:
    """Describe a window: title, class, pid, rect and state flags."""
    if not HAS_WIN32:
        return {"handle": int(handle), "error": "pywin32 not installed — run `pip install pywin32`"}
    try:
        rect = win32gui.GetWindowRect(handle)
        _, pid = win32process.GetWindowThreadProcessId(handle)
        try:
            placement = win32gui.GetWindowPlacement(handle)
        except Exception:
            placement = None
        state = {
            "handle": int(handle),
            "title": win32gui.GetWindowText(handle),
            "class": win32gui.GetClassName(handle),
            "pid": int(pid or 0),
            "rect": {
                "x": int(rect[0]),
                "y": int(rect[1]),
                "width": int(rect[2] - rect[0]),
                "height": int(rect[3] - rect[1]),
            },
            "minimized": bool(win32gui.IsIconic(handle)),
            "maximized": bool(placement and int(placement[1]) == win32con.SW_SHOWMAXIMIZED),
            "visible": bool(win32gui.IsWindowVisible(handle)),
            "foreground": bool(win32gui.GetForegroundWindow() == handle),
        }
        if placement and (state["minimized"] or state["maximized"]):
            try:
                normal = placement[4]
                state["normal_rect"] = {
                    "x": int(normal[0]),
                    "y": int(normal[1]),
                    "width": int(normal[2] - normal[0]),
                    "height": int(normal[3] - normal[1]),
                }
            except Exception:
                pass
        return state
    except Exception as e:
        return {"handle": int(handle), "error": str(e)}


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


_LAUNCH_WINDOW_TIMEOUT = 8.0


def launch_app(name: str, args: str = "", wait: float = _LAUNCH_WINDOW_TIMEOUT) -> dict:
    """Launch an app via PowerShell Start-Process and wait for its window.

    Returns a dict: name, pid, handle, state (window_state() or None), error.
    """
    import subprocess

    result: dict = {"name": name, "pid": 0, "handle": 0, "state": None, "error": None}
    before = {w.handle for w in enumerate_windows()} if HAS_WIN32 else set()
    try:
        safe_name = name.replace("'", "''")
        cmd = f"$p = Start-Process '{safe_name}'"
        if args:
            safe_args = args.replace("'", "''")
            cmd += f" -ArgumentList '{safe_args}'"
        cmd += " -PassThru; $p.Id"
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], timeout=15, capture_output=True)
        stdout = proc.stdout.decode("utf-8", "replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
        stderr = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
        if proc.returncode != 0:
            result["error"] = stderr.strip() or f"Start-Process exit code {proc.returncode}"
            return result
        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        if lines:
            try:
                result["pid"] = int(lines[-1])
            except ValueError:
                pass
    except Exception as e:
        result["error"] = str(e)
        return result
    if not HAS_WIN32:
        result["error"] = "pywin32 not installed — cannot inspect windows"
        return result
    deadline = time.monotonic() + max(0.0, float(wait))
    while True:
        windows = enumerate_windows()
        handle = 0
        if result["pid"]:
            for w in windows:
                if w.pid == result["pid"]:
                    handle = w.handle
                    break
        if not handle:
            for w in windows:
                if w.handle not in before:
                    handle = w.handle
                    break
        if handle:
            result["handle"] = handle
            result["state"] = window_state(handle)
            return result
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    result["error"] = f"no window appeared within {wait:g}s"
    return result


def resize_window(handle: int, width: int, height: int) -> dict:
    """Resize a window by handle and return its new state."""
    if not HAS_WIN32:
        return {"handle": int(handle), "error": "pywin32 not installed — run `pip install pywin32`"}
    rect = win32gui.GetWindowRect(handle)
    win32gui.MoveWindow(handle, rect[0], rect[1], int(width), int(height), True)
    time.sleep(0.1)
    return window_state(handle)


def maximize_window(handle: int) -> dict:
    """Maximize a window by handle and return its new state."""
    if not HAS_WIN32:
        return {"handle": int(handle), "error": "pywin32 not installed — run `pip install pywin32`"}
    win32gui.ShowWindow(handle, win32con.SW_MAXIMIZE)
    time.sleep(0.2)
    return window_state(handle)


def minimize_window(handle: int) -> dict:
    """Minimize a window by handle and return its new state."""
    if not HAS_WIN32:
        return {"handle": int(handle), "error": "pywin32 not installed — run `pip install pywin32`"}
    win32gui.ShowWindow(handle, win32con.SW_MINIMIZE)
    time.sleep(0.2)
    return window_state(handle)


def close_window(handle: int, wait: float = 1.0) -> dict:
    """Send WM_CLOSE to a window and briefly wait for it to close."""
    if not HAS_WIN32:
        return {
            "handle": int(handle),
            "title": "",
            "pid": 0,
            "closed": False,
            "state": {"handle": int(handle), "error": "pywin32 not installed — run `pip install pywin32`"},
        }
    before = window_state(handle)
    if before.get("error"):
        return {"handle": int(handle), "title": "", "pid": 0, "closed": False, "state": before}
    try:
        win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
    except Exception as e:
        before = dict(before)
        before["error"] = str(e)
        return {
            "handle": int(handle),
            "title": before.get("title", ""),
            "pid": before.get("pid", 0),
            "closed": False,
            "state": before,
        }
    deadline = time.monotonic() + max(0.0, float(wait))
    while time.monotonic() < deadline:
        if not win32gui.IsWindow(handle):
            break
        time.sleep(0.1)
    closed = not bool(win32gui.IsWindow(handle))
    return {
        "handle": int(handle),
        "title": before.get("title", ""),
        "pid": before.get("pid", 0),
        "closed": closed,
        "state": before if closed else window_state(handle),
    }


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
