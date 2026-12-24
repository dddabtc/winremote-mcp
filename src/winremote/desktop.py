"""Win32 desktop interactions — screenshots, window enumeration, UI elements."""

from __future__ import annotations

import base64
import ctypes
import io
import locale
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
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

from PIL import Image, ImageDraw, ImageFont, ImageGrab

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
# Snapshot: window/region capture, coordinate grid, save to file
# ---------------------------------------------------------------------------

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


def _virtual_screen_rect() -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the virtual desktop in screen coordinates."""
    if HAS_WIN32:
        try:
            x = win32api.GetSystemMetrics(_SM_XVIRTUALSCREEN)
            y = win32api.GetSystemMetrics(_SM_YVIRTUALSCREEN)
            w = win32api.GetSystemMetrics(_SM_CXVIRTUALSCREEN)
            h = win32api.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
            if w > 0 and h > 0:
                return (x, y, x + w, y + h)
        except Exception:
            pass
    try:
        img = ImageGrab.grab(all_screens=True)
        return (0, 0, img.width, img.height)
    except Exception:
        return (0, 0, 0, 0)


def _resolve_capture_rect(
    window: int,
    region: tuple[int, int, int, int] | None,
    monitor: int,
) -> tuple[tuple[int, int, int, int], str]:
    """Resolve which screen rectangle to capture and return (bbox, target label)."""
    screen = _virtual_screen_rect()
    if screen[2] <= screen[0] or screen[3] <= screen[1]:
        raise RuntimeError("Could not determine the screen bounds")
    if window and region is not None:
        raise ValueError("specify either 'window' or 'region', not both")
    if window:
        if not HAS_WIN32:
            raise RuntimeError("pywin32 not installed — window capture requires it")
        hwnd = int(window)
        if not win32gui.IsWindow(hwnd):
            raise ValueError(f"window handle {hwnd} not found")
        title = win32gui.GetWindowText(hwnd)
        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
        left = max(wl, screen[0])
        top = max(wt, screen[1])
        right = min(wr, screen[2])
        bottom = min(wb, screen[3])
        if right <= left or bottom <= top:
            raise ValueError(
                f"window [{hwnd}] '{title}' is minimized or outside the screen "
                f"(rect {wl},{wt},{wr},{wb}; screen {screen[0]},{screen[1]}-{screen[2]},{screen[3]})"
            )
        return (left, top, right, bottom), f"window [{hwnd}] '{title}'"
    if region is not None:
        x, y, w, h = region
        if w <= 0 or h <= 0:
            raise ValueError(f"region {x},{y},{w},{h} has non-positive size")
        left = max(x, screen[0])
        top = max(y, screen[1])
        right = min(x + w, screen[2])
        bottom = min(y + h, screen[3])
        if right <= left or bottom <= top:
            raise ValueError(
                f"region {x},{y},{w},{h} is outside the screen {screen[0]},{screen[1]}-{screen[2]},{screen[3]}"
            )
        return (left, top, right, bottom), f"region x={left} y={top} w={right - left} h={bottom - top}"
    if monitor and monitor > 0:
        bbox = _get_monitor_bbox(monitor)
        left = max(bbox[0], screen[0])
        top = max(bbox[1], screen[1])
        right = min(bbox[2], screen[2])
        bottom = min(bbox[3], screen[3])
        if right <= left or bottom <= top:
            raise ValueError(f"monitor {monitor} is outside the virtual screen")
        return (left, top, right, bottom), f"monitor {monitor}"
    return screen, "full desktop"


def _draw_grid(img: Image.Image, origin_x: int, origin_y: int, scale: float, step: int) -> None:
    """Draw a coordinate grid over *img* in place.

    Lines sit at multiples of *step* in screen coordinates and their labels
    show screen coordinates, so they stay meaningful when the image is
    downscaled by *scale*.
    """
    if step <= 0:
        step = 100
    width, height = img.size
    x_end = origin_x + int(round(width / scale))
    y_end = origin_y + int(round(height / scale))
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    line_color = (0, 160, 255, 110)
    label_bg = (0, 0, 0, 170)
    label_fg = (255, 255, 255, 240)
    try:
        font = ImageFont.truetype("arial.ttf", 12)
    except Exception:
        font = ImageFont.load_default()

    # Label every k-th line so labels stay readable after downscaling.
    label_every = max(1, int(math.ceil(36.0 / max(step * scale, 1e-6))))

    xs = range(math.ceil(origin_x / step) * step, x_end + 1, step)
    for index, sx in enumerate(xs):
        px = int(round((sx - origin_x) * scale))
        if not 0 <= px < width:
            continue
        draw.line([(px, 0), (px, height)], fill=line_color, width=1)
        if index % label_every == 0:
            text = str(sx)
            tw = draw.textlength(text, font=font)
            tx = px + 2 if px + tw + 8 < width else max(0, px - tw - 4)
            draw.rectangle([tx - 2, 2, tx + tw + 2, 16], fill=label_bg)
            draw.text((tx, 3), text, fill=label_fg, font=font)

    ys = range(math.ceil(origin_y / step) * step, y_end + 1, step)
    for index, sy in enumerate(ys):
        py = int(round((sy - origin_y) * scale))
        if not 0 <= py < height:
            continue
        draw.line([(0, py), (width, py)], fill=line_color, width=1)
        if index % label_every == 0:
            text = str(sy)
            tw = draw.textlength(text, font=font)
            draw.rectangle([2, py + 1, tw + 8, py + 17], fill=label_bg)
            draw.text((5, py + 2), text, fill=label_fg, font=font)

    img.paste(overlay, (0, 0), overlay)


def _save_snapshot(img: Image.Image, save_path: str, quality: int) -> dict:
    """Save *img* to *save_path* and return metadata about the written file."""
    raw = os.path.expanduser(save_path.strip())
    if not raw:
        raise ValueError("save_path is empty")
    path = Path(raw)
    if raw.endswith(("/", "\\")) or (path.exists() and path.is_dir()):
        path = path / f"snapshot-{time.strftime('%Y%m%d-%H%M%S')}.jpg"
    fmt = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}.get(path.suffix.lower())
    if fmt is None:
        path = path.with_suffix(".jpg")
        fmt = "JPEG"
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "PNG":
        img.save(path, format="PNG")
    else:
        img.save(path, format="JPEG", quality=quality, optimize=True)
    return {"path": str(path), "bytes": path.stat().st_size, "format": fmt}


def capture_snapshot(
    quality: int = 75,
    max_width: int = 0,
    monitor: int = 0,
    window: int = 0,
    region: tuple[int, int, int, int] | None = None,
    grid: bool = False,
    grid_step: int = 100,
    save_path: str = "",
) -> tuple[str, dict]:
    """Capture the desktop (or a window/region/monitor), optionally add a grid and save it.

    Returns ``(base64 JPEG, metadata)``. Metadata reports the captured screen
    rectangle, native and output image sizes, the downscale factor and the
    saved file (when ``save_path`` is given), so callers can map image
    coordinates back to screen coordinates honestly.
    """
    bbox, target = _resolve_capture_rect(window, region, monitor)
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    if img.mode in ("RGBA", "LA"):
        img = img.convert("RGB")
    origin_x, origin_y = bbox[0], bbox[1]
    native_w, native_h = img.size
    scale = 1.0
    if max_width > 0 and img.width > max_width:
        scale = max_width / img.width
        img = img.resize((max_width, int(round(img.height * scale))), Image.Resampling.LANCZOS)
    step = grid_step if grid_step > 0 else 100
    if grid:
        _draw_grid(img, origin_x, origin_y, scale, step)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    meta = {
        "target": target,
        "region": {"x": origin_x, "y": origin_y, "width": native_w, "height": native_h},
        "native": {"width": native_w, "height": native_h},
        "image": {"width": img.width, "height": img.height},
        "scale": scale,
        "grid": bool(grid),
        "grid_step": step if grid else 0,
        "saved": None,
    }
    if save_path:
        meta["saved"] = _save_snapshot(img, save_path, quality)
    return base64.b64encode(buf.getvalue()).decode(), meta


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
