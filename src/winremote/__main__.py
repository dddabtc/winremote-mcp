"""winremote-mcp — CLI entry point and MCP tool definitions."""

from __future__ import annotations

import base64
import fnmatch
import inspect
import os
import platform
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

import click
from click.core import ParameterSource

try:
    import pyautogui

    PYAUTOGUI_IMPORT_ERROR: Exception | None = None
except Exception as e:  # pragma: no cover - environment-specific import failure
    pyautogui = None
    PYAUTOGUI_IMPORT_ERROR = e
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ImageContent, TextContent

try:
    from mcp.types import ToolAnnotations
except ImportError:
    from fastmcp.tools import ToolAnnotations

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from winremote import __version__, desktop, network, ocr, process_mgr, recording, registry, services
from winremote.config import discover_config_path, load_config
from winremote.security import IPAllowlistMiddleware, is_loopback_bind_host, parse_ip_allowlist, validate_fetch_url
from winremote.taskmanager import manager as task_manager
from winremote.tiers import ALL_TOOLS, TOOL_TIERS, get_tier_names, parse_tool_csv, resolve_enabled_tools

load_dotenv()


def _patch_fastmcp_streamable_http_get_probe() -> None:
    """Make session-less GET /mcp probes return 405 instead of 400."""
    try:
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    except Exception:
        return

    original = getattr(StreamableHTTPSessionManager, "handle_request", None)
    if original is None or getattr(StreamableHTTPSessionManager, "_winremote_get_probe_patched", False):
        return

    async def patched_handle_request(self, scope, receive, send):
        request = Request(scope, receive)
        if request.method == "GET" and not request.headers.get("mcp-session-id"):
            accept = (request.headers.get("accept") or "").lower()
            if "text/event-stream" in accept:
                response = Response(status_code=405, headers={"Allow": "POST, GET"})
                await response(scope, receive, send)
                return
        return await original(self, scope, receive, send)

    StreamableHTTPSessionManager.handle_request = patched_handle_request
    StreamableHTTPSessionManager._winremote_get_probe_patched = True


_patch_fastmcp_streamable_http_get_probe()


def _fastmcp_uvicorn_config_kwarg(server: FastMCP) -> str:
    """Return the uvicorn config keyword supported by the installed FastMCP."""
    params = inspect.signature(server.run_http_async).parameters
    if "uvicorn_config" in params:
        return "uvicorn_config"
    if "uvicorn_args" in params:
        return "uvicorn_args"
    return "uvicorn_config"


if pyautogui is not None:
    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0.05

mcp = FastMCP(
    "winremote-mcp",
    instructions=(
        "Windows Remote MCP Server. Provides desktop control, window management, "
        "shell execution, file operations, network tools, registry, services, "
        "and system management tools for a Windows machine."
    ),
)


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):
    return JSONResponse({"status": "ok", "version": __version__})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _tobool(v: bool | str) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).lower() in ("true", "1", "yes")


def _require_pyautogui(tool_name: str = "This tool") -> str | None:
    """Return an error string if pyautogui is unavailable, else None."""
    if pyautogui is not None:
        return None
    detail = f" ({PYAUTOGUI_IMPORT_ERROR})" if PYAUTOGUI_IMPORT_ERROR else ""
    return (
        f"Error: pyautogui is unavailable — {tool_name} requires an interactive desktop session"
        f" with GUI support{detail}."
    )


def _check_win32(tool_name: str = "This tool") -> str | None:
    """Return an error string if pywin32 is unavailable, else None."""
    pyautogui_error = _require_pyautogui(tool_name)
    if pyautogui_error:
        return pyautogui_error
    if not desktop.HAS_WIN32:
        return f"Error: pywin32 not installed — {tool_name} requires it. Run `pip install pywin32` on the Windows host."
    return None


# ============================= DESKTOP CONTROL =============================


@mcp.tool(
    annotations=ToolAnnotations(
        title="Snapshot",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def Snapshot(
    use_vision: bool | str = True,
    quality: int = 75,
    max_width: int = 0,
    monitor: int = 0,
) -> list:
    """Capture desktop screenshot, window list, and interactive UI elements.

    Args:
        use_vision: Include screenshot image (default True).
        quality: JPEG quality 1-100 (default 75). Lower = smaller.
        max_width: Max image width in pixels. 0=native resolution (default). Set to e.g. 1920 to downscale.
        monitor: Monitor to capture. 0=all monitors (default), 1/2/3=specific monitor.

    Returns a list containing:
    - Screenshot image as JPEG (if use_vision=True)
    - Text summary of windows and UI elements
    """
    try:
        parts = []
        use_vision = _tobool(use_vision)

        # Screenshot (auto-reconnect session if grab fails)
        if use_vision:
            try:
                b64 = desktop.take_screenshot(quality=quality, max_width=max_width, monitor=monitor)
            except Exception as screenshot_error:
                # Check if a disconnected session is the cause
                reconnect_result = _ensure_session_connected()
                if reconnect_result is not None:
                    # Session wasn't disconnected (or reconnect failed) — not a session issue
                    raise ToolError(f"Snapshot error: {screenshot_error}") from screenshot_error
                # Session was disconnected and reconnected, retry
                try:
                    b64 = desktop.take_screenshot(quality=quality, max_width=max_width, monitor=monitor)
                except Exception as retry_error:
                    raise ToolError(f"Snapshot error (after session reconnect): {retry_error}") from retry_error
            parts.append(ImageContent(type="image", data=b64, mimeType="image/jpeg"))

        # Window list
        windows = desktop.enumerate_windows()
        win_lines = [f"**System Language:** {desktop._get_system_language()}", "", "**Windows:**"]
        for w in windows:
            win_lines.append(f"  [{w.handle}] {w.title} ({w.width}x{w.height} at {w.rect[0]},{w.rect[1]})")

        # Interactive elements from foreground window
        elements = desktop.get_interactive_elements()
        if elements:
            win_lines.append("")
            win_lines.append("**Interactive Elements (foreground window):**")
            for el in elements[:50]:  # limit
                r = el["rect"]
                cx = (r["left"] + r["right"]) // 2
                cy = (r["top"] + r["bottom"]) // 2
                label = el["text"] or el["class"]
                win_lines.append(f"  [{el['index']}] {label} — center ({cx},{cy})")

        parts.append(TextContent(type="text", text="\n".join(win_lines)))
        return parts
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"Snapshot error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Click",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Click(
    x: int,
    y: int,
    button: str = "left",
    action: str = "click",
) -> str:
    """Mouse click at screen coordinates.

    Args:
        x: X coordinate.
        y: Y coordinate.
        button: 'left', 'right', or 'middle'.
        action: 'click', 'double', or 'hover'.
    """
    try:
        if action == "hover":
            pyautogui.moveTo(x, y)
            return f"Hovered at ({x},{y})"
        elif action == "double":
            pyautogui.doubleClick(x, y, button=button)
            return f"Double-clicked {button} at ({x},{y})"
        else:
            pyautogui.click(x, y, button=button)
            return f"Clicked {button} at ({x},{y})"
    except Exception as e:
        raise ToolError(f"Click error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Type",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Type(
    text: str,
    x: int = 0,
    y: int = 0,
    clear: bool | str = False,
    press_enter: bool | str = False,
) -> str:
    """Type text, optionally at specific coordinates.

    Args:
        text: Text to type.
        x: X coordinate (0 = current position).
        y: Y coordinate (0 = current position).
        clear: Clear existing content first (Ctrl+A, Delete).
        press_enter: Press Enter after typing.
    """
    try:
        if x or y:
            pyautogui.click(x, y)
            time.sleep(0.1)
        if _tobool(clear):
            pyautogui.hotkey("ctrl", "a")
            pyautogui.press("delete")
            time.sleep(0.05)
        pyautogui.typewrite(text, interval=0.02) if text.isascii() else pyautogui.write(text)
        if _tobool(press_enter):
            pyautogui.press("enter")
        return f"Typed {len(text)} chars"
    except Exception as e:
        raise ToolError(f"Type error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Scroll",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Scroll(
    amount: int,
    x: int = 0,
    y: int = 0,
    horizontal: bool | str = False,
) -> str:
    """Scroll at a position.

    Args:
        amount: Scroll amount (positive=up/right, negative=down/left).
        x: X coordinate (0 = current).
        y: Y coordinate (0 = current).
        horizontal: Horizontal scroll instead of vertical.
    """
    try:
        if x or y:
            pyautogui.moveTo(x, y)
        if _tobool(horizontal):
            pyautogui.hscroll(amount)
        else:
            pyautogui.scroll(amount)
        direction = "horizontally" if _tobool(horizontal) else "vertically"
        return f"Scrolled {amount} {direction}"
    except Exception as e:
        raise ToolError(f"Scroll error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Move",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Move(
    x: int,
    y: int,
    drag: bool | str = False,
    start_x: int = 0,
    start_y: int = 0,
    duration: float = 0.3,
) -> str:
    """Move mouse or drag to position.

    Args:
        x: Target X.
        y: Target Y.
        drag: If true, drag from start position to target.
        start_x: Drag start X.
        start_y: Drag start Y.
        duration: Movement duration in seconds.
    """
    try:
        if _tobool(drag):
            if start_x or start_y:
                pyautogui.moveTo(start_x, start_y)
            pyautogui.drag(x - pyautogui.position()[0], y - pyautogui.position()[1], duration=duration)
            return f"Dragged to ({x},{y})"
        else:
            pyautogui.moveTo(x, y, duration=duration)
            return f"Moved to ({x},{y})"
    except Exception as e:
        raise ToolError(f"Move error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Shortcut",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Shortcut(keys: str) -> str:
    """Execute keyboard shortcut.

    Args:
        keys: Shortcut string, e.g. 'ctrl+c', 'alt+tab', 'win+e'.
    """
    try:
        parts = [k.strip() for k in keys.lower().split("+")]
        pyautogui.hotkey(*parts)
        return f"Executed shortcut: {keys}"
    except Exception as e:
        raise ToolError(f"Shortcut error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Wait",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def Wait(seconds: float = 1.0) -> str:
    """Pause execution.

    Args:
        seconds: Seconds to wait.
    """
    time.sleep(seconds)
    return f"Waited {seconds}s"


# =========================== WINDOW MANAGEMENT ============================


@mcp.tool(
    annotations=ToolAnnotations(
        title="FocusWindow",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def FocusWindow(title: str = "", handle: int = 0) -> str:
    """Bring a window to the foreground.

    Args:
        title: Window title (fuzzy matched).
        handle: Window handle (exact).
    """
    err = _check_win32("FocusWindow")
    if err:
        raise ToolError(err)
    try:
        return desktop.focus_window(title=title or None, handle=handle or None)
    except Exception as e:
        raise ToolError(f"FocusWindow error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="MinimizeAll",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def MinimizeAll() -> str:
    """Minimize all windows (Win+D — show desktop)."""
    try:
        return desktop.minimize_all()
    except Exception as e:
        raise ToolError(f"MinimizeAll error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="App",
        destructiveHint=False,
        openWorldHint=True,
    )
)
def App(
    action: str = "launch",
    name: str = "",
    args: str = "",
    handle: int = 0,
    width: int = 0,
    height: int = 0,
) -> str:
    """Launch, switch to, or resize an application.

    Args:
        action: 'launch', 'switch', or 'resize'.
        name: Application name or path (for launch/switch).
        args: Arguments (for launch).
        handle: Window handle (for resize/switch).
        width: New width (for resize).
        height: New height (for resize).
    """
    try:
        if action == "launch":
            return desktop.launch_app(name, args)
        elif action == "switch":
            err = _check_win32("App(switch)")
            if err:
                raise ToolError(err)
            return desktop.focus_window(title=name or None, handle=handle or None)
        elif action == "resize":
            err = _check_win32("App(resize)")
            if err:
                raise ToolError(err)
            if not handle:
                raise ToolError("resize requires a window handle")
            return desktop.resize_window(handle, width, height)
        raise ToolError(f"Unknown action: {action}")
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"App error: {e}") from e


# =========================== REMOTE MANAGEMENT ============================


@mcp.tool(
    annotations=ToolAnnotations(
        title="Shell",
        destructiveHint=True,
        openWorldHint=True,
    )
)
def Shell(command: str, timeout: int = 30, cwd: str = "") -> str:
    """Execute a PowerShell command.

    Args:
        command: PowerShell command to execute.
        timeout: Timeout in seconds (default 30).
        cwd: Working directory. If provided, the command runs inside that directory.
    """
    try:
        if cwd:
            safe_cwd = cwd.replace("'", "''")
            command = f"Set-Location -LiteralPath '{safe_cwd}'; {command}"
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = result.stdout
        if result.stderr:
            output += f"\n[STDERR] {result.stderr}"
        if result.returncode != 0:
            output += f"\n[Exit code: {result.returncode}]"
        return output.strip() or "(no output)"
    except subprocess.TimeoutExpired as e:
        raise ToolError(f"Command timed out after {timeout}s") from e
    except Exception as e:
        raise ToolError(f"Shell error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="GetClipboard",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def GetClipboard() -> str:
    """Read the Windows clipboard text content."""
    err = _check_win32("GetClipboard")
    if err:
        raise ToolError(err)
    try:
        return desktop.get_clipboard()
    except Exception as e:
        raise ToolError(f"GetClipboard error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="SetClipboard",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def SetClipboard(text: str) -> str:
    """Set the Windows clipboard text content.

    Args:
        text: Text to place on clipboard.
    """
    err = _check_win32("SetClipboard")
    if err:
        raise ToolError(err)
    try:
        return desktop.set_clipboard(text)
    except Exception as e:
        raise ToolError(f"SetClipboard error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="ListProcesses",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def ListProcesses(
    filter: str = "",
    sort_by: str = "memory",
    limit: int = 30,
) -> str:
    """List running processes with CPU and memory usage.

    Args:
        filter: Fuzzy filter by process name.
        sort_by: Sort by 'cpu', 'memory', or 'name'.
        limit: Max number of processes to return.
    """
    try:
        return process_mgr.list_processes(filter_name=filter, sort_by=sort_by, limit=limit)
    except Exception as e:
        raise ToolError(f"ListProcesses error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="KillProcess",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def KillProcess(pid: int = 0, name: str = "") -> str:
    """Kill a process by PID or name.

    Args:
        pid: Process ID.
        name: Process name (fuzzy matched).
    """
    try:
        return process_mgr.kill_process(pid=pid, name=name)
    except Exception as e:
        raise ToolError(f"KillProcess error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="GetSystemInfo",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def GetSystemInfo() -> str:
    """Get system information: CPU, memory, disk, network, uptime."""
    try:
        return process_mgr.get_system_info()
    except Exception as e:
        raise ToolError(f"GetSystemInfo error: {e}") from e


def _ensure_session_connected(force: bool = False) -> str | None:
    """Reconnect a disconnected desktop session to console.

    Returns None on success or if already connected, error string on failure.
    """
    try:
        result = subprocess.run(["query", "session"], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return f"Failed to query sessions: {result.stderr}"

        lines = result.stdout.strip().split("\n")
        user_session_id = None
        is_disconnected = False

        for line in lines[1:]:
            line = line.lstrip(">").strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 4:
                continue
            # Format: sessionname username ID state ...
            # or:     sessionname          ID state ... (no user)
            name = parts[0].lower()
            if name in ("services", "rdp-tcp"):
                continue
            # Find the numeric session ID and state
            for i, p in enumerate(parts[1:], 1):
                if p.isdigit():
                    sid = int(p)
                    if i + 1 < len(parts):
                        state = parts[i + 1].lower()
                        # Check if there's a username before the ID
                        has_user = i > 1 and not parts[i - 1].isdigit()
                        if has_user or name == "console":
                            user_session_id = sid
                            # Chinese Windows: 已断开=Disc, 运行中=Active
                            is_disconnected = state in (
                                "disc",
                                "断开",
                                "已断开",
                                "disconnected",
                            )
                    break

        if user_session_id is None:
            return "No user session found"

        if not is_disconnected and not force:
            return None  # Already connected

        result = subprocess.run(
            ["tscon", str(user_session_id), "/dest:console"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip() or "Unknown error"
            return f"tscon failed: {err}"
        time.sleep(1)  # Wait for session to stabilize
        return None
    except subprocess.TimeoutExpired:
        return "Session reconnect timed out"
    except Exception as e:
        return f"Session reconnect error: {e}"


@mcp.tool(annotations=ToolAnnotations(title="ReconnectSession", readOnlyHint=False))
def ReconnectSession(force: bool = False) -> list:
    """Reconnect a disconnected Windows desktop session to the console.

    This enables screenshot and UI automation tools to work when no RDP
    client is actively connected. Runs 'tscon' to attach the user's
    session to the console.

    Args:
        force: Reconnect even if session appears active (default False).
    """
    err = _ensure_session_connected(force=force)
    if err:
        raise ToolError(f"ReconnectSession failed: {err}")
    return [TextContent(type="text", text="Session connected to console")]


@mcp.tool(
    annotations=ToolAnnotations(
        title="Notification",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def Notification(title: str = "winremote-mcp", message: str = "") -> str:
    """Show a Windows toast notification.

    Args:
        title: Notification title.
        message: Notification body text.
    """
    try:
        return desktop.show_notification(title, message)
    except Exception as e:
        raise ToolError(f"Notification error: {e}") from e


class _NoRedirectHandler(__import__("urllib.request").request.HTTPRedirectHandler):
    """urllib handler that rejects automatic redirects after surfacing target URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise __import__("urllib.error").error.HTTPError(newurl, code, "Redirects are not allowed", headers, fp)


def _open_validated_fetch_url(url: str, *, headers: dict[str, str] | None = None, timeout: int = 15):
    """Open a validated URL without following redirects.

    urllib follows redirects by default. For SSRF-sensitive server-side fetches,
    redirects must be blocked because a public URL could redirect to loopback or
    private infrastructure after the initial validation.
    """
    import urllib.error
    import urllib.request

    allowed, reason = validate_fetch_url(url)
    if not allowed:
        raise ValueError(reason)
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            location = exc.headers.get("Location", "") if exc.headers else ""
            if location:
                redirected = urllib.request.urljoin(url, location)
                redirect_allowed, redirect_reason = validate_fetch_url(redirected)
                if not redirect_allowed:
                    raise ValueError(f"redirect blocked: {redirect_reason}") from exc
            raise ValueError("redirects are not allowed") from exc
        raise


@mcp.tool(
    annotations=ToolAnnotations(
        title="PlaySound",
        destructiveHint=False,
        openWorldHint=False,
    )
)
def PlaySound(path: str | None = None, url: str | None = None) -> str:
    """Play an audio file on the Windows host.

    Supports .wav files natively. For .mp3/.ogg files, uses Windows Media Player.

    Args:
        path: Local file path to an audio file (e.g. C:\\Music\\alert.wav).
        url: URL to an audio file (will be downloaded to a temp file first).
    """
    import tempfile

    tmp_path = None
    try:
        if not path and not url:
            raise ToolError("PlaySound error: provide either 'path' (local file) or 'url' (remote file)")

        if url and not path:
            allowed, reason = validate_fetch_url(url)
            if not allowed:
                raise ToolError(f"PlaySound error: blocked URL: {reason}")
            suffix = ".wav"
            if ".mp3" in url:
                suffix = ".mp3"
            elif ".ogg" in url:
                suffix = ".ogg"
            fd, tmp_path = tempfile.mkstemp(suffix=suffix)
            os.close(fd)
            with _open_validated_fetch_url(url, timeout=15) as resp, open(tmp_path, "wb") as out:
                remaining = 10 * 1024 * 1024
                while True:
                    chunk = resp.read(min(65536, remaining + 1))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ToolError("PlaySound error: remote file exceeds 10 MB limit")
                    out.write(chunk)
            path = tmp_path

        ext = os.path.splitext(path)[1].lower()
        # Use single quotes to prevent PowerShell variable expansion / injection
        safe_path = path.replace("'", "''")

        if ext in (".mp3", ".ogg", ".wma", ".m4a"):
            # Use WPF MediaPlayer for non-WAV formats
            ps_command = (
                "Add-Type -AssemblyName presentationCore; "
                "$p = New-Object System.Windows.Media.MediaPlayer; "
                f"$p.Open([uri]'{safe_path}'); "
                "$p.Play(); "
                "Start-Sleep -Milliseconds 500; "
                "while ($p.NaturalDuration.HasTimeSpan -and "
                "$p.Position -lt $p.NaturalDuration.TimeSpan) "
                "{ Start-Sleep -Milliseconds 200 }; "
                "$p.Close()"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_command],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                raise ToolError(f"PlaySound error: {result.stderr}")
        else:
            # WAV: use SoundPlayer with PlaySync (blocks until done)
            ps_command = f"(New-Object System.Media.SoundPlayer '{safe_path}').PlaySync()"
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_command],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                raise ToolError(f"PlaySound error: {result.stderr}")

        return f"Played: {path}"
    except subprocess.TimeoutExpired as e:
        raise ToolError("PlaySound timed out (audio may still be playing)") from e
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"PlaySound error: {e}") from e
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


@mcp.tool(
    annotations=ToolAnnotations(
        title="LockScreen",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def LockScreen() -> str:
    """Lock the Windows workstation."""
    try:
        return desktop.lock_screen()
    except Exception as e:
        raise ToolError(f"LockScreen error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="Scrape",
        readOnlyHint=True,
        openWorldHint=True,
    )
)
def Scrape(url: str) -> str:
    """Fetch URL content and return as markdown.

    Args:
        url: URL to fetch.
    """
    try:
        from markdownify import markdownify

        with _open_validated_fetch_url(url, headers={"User-Agent": "winremote-mcp/0.4"}, timeout=15) as resp:
            html = resp.read(1024 * 1024 + 1)
            if len(html) > 1024 * 1024:
                raise ToolError("Scrape error: response exceeds 1 MB limit")
            html = html.decode("utf-8", errors="replace")
        md = markdownify(html, heading_style="ATX", strip=["script", "style"])
        # Truncate
        if len(md) > 50000:
            md = md[:50000] + "\n\n[... truncated]"
        return md
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"Scrape error: {e}") from e


# ============================== FILE OPERATIONS ============================

_FILE_SORT_FIELDS = ("name", "mtime", "size")


def _file_base_dir() -> Path:
    """Base directory for relative file-tool paths (same default as Shell: %TEMP%)."""
    for key in ("TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            return Path(value)
    return Path(tempfile.gettempdir())


def _resolve_file_path(path: str) -> Path:
    """Expand ~/%VARS% and resolve relative paths against %TEMP% (not server cwd)."""
    raw = "" if path is None else str(path)
    expanded = os.path.expandvars(os.path.expanduser(raw))
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = _file_base_dir() / candidate
    return Path(os.path.abspath(str(candidate)))


def _file_path_hint(path: str, resolved: Path, *, directory: bool = False) -> str:
    """Actionable path hint for file-tool errors."""
    base = _file_base_dir()
    example = r"C:\Users\mark\Downloads" if directory else r"C:\Users\mark\Downloads\file.txt"
    raw = "" if path is None else str(path)
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if not Path(expanded).is_absolute():
        return (
            f"'{path}' resolved to '{resolved}'; relative paths resolve against %TEMP% ('{base}'), "
            f"not the server cwd — use an absolute Windows path (e.g. {example}) or ~."
        )
    return (
        f"'{path}' resolved to '{resolved}'; check that this absolute path exists "
        f"(use ~ for the user profile, e.g. {example})."
    )


def _match_file_pattern(pattern: str, name: str, rel: Path) -> bool:
    """Case-insensitive glob (against name/relative path) or plain substring match."""
    pat = pattern.strip()
    if not pat:
        return True
    low = pat.lower()
    name_l = name.lower()
    rel_l = rel.as_posix().lower()
    if any(ch in low for ch in "*?["):
        if fnmatch.fnmatch(name_l, low):
            return True
        return ("/" in low or "\\" in low) and fnmatch.fnmatch(rel_l, low.replace("\\", "/"))
    if low in name_l:
        return True
    return ("/" in low or "\\" in low) and low.replace("\\", "/") in rel_l


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileRead",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileRead(path: str, encoding: str = "utf-8", offset: int = 0, limit: int = 0) -> str:
    """Read file content. Returns base64 for binary files.

    Args:
        path: File path. Relative paths resolve against %TEMP% (same default as Shell);
            absolute paths are recommended. Supports ~ and %ENV% expansion.
        encoding: Text encoding (default utf-8). Use 'binary' for base64 output.
        offset: Text mode: number of lines to skip (0 = start). Binary mode: byte offset.
        limit: Text mode: max lines to return (0 = all). Binary mode: max bytes (0 = all).
    """
    p: Path | None = None
    try:
        p = _resolve_file_path(path)
        if not p.exists():
            raise ToolError(f"File not found: {path} — {_file_path_hint(path, p)}")
        if p.is_dir():
            raise ToolError(
                f"FileRead error: '{path}' is a directory — {_file_path_hint(path, p)}; "
                "pass a file path or use FileList."
            )
        offset = max(0, int(offset))
        limit = max(0, int(limit))
        if encoding == "binary":
            data = p.read_bytes()
            if offset or limit:
                end = offset + limit if limit else None
                data = data[offset:end]
            return base64.b64encode(data).decode()
        text = p.read_text(encoding=encoding, errors="replace")
        if not offset and not limit:
            if len(text) > 100000:
                text = text[:100000] + "\n\n[... truncated at 100KB]"
            return text
        lines = text.splitlines(keepends=True)
        total = len(lines)
        if total == 0:
            return "[empty file]"
        if offset >= total:
            return f"[offset {offset} is past end of file ({total} lines)]"
        end = total if not limit else min(total, offset + limit)
        selected = "".join(lines[offset:end])
        if len(selected) > 100000:
            selected = selected[:100000] + "\n\n[... truncated at 100KB]"
        result = f"[lines {offset + 1}-{end} of {total}]\n{selected}"
        if end < total:
            if not result.endswith(("\n", "\r")):
                result += "\n"
            result += f"[... {total - end} more lines; next offset={end}]"
        return result
    except ToolError:
        raise
    except Exception as e:
        where = f" — path '{path}' resolved to '{p}'" if p is not None else f" — path '{path}'"
        raise ToolError(f"FileRead error: {e}{where}") from e


def _resolve_newline(value: str | None) -> str | None:
    """Map a newline mode to its terminator (None = keep content as-is)."""
    key = "" if value is None else str(value)
    if key == "":
        return None
    if key in ("\n", "lf", "unix"):
        return "\n"
    if key in ("\r\n", "crlf", "windows"):
        return "\r\n"
    if key in ("native", "os"):
        return os.linesep
    raise ToolError(f"invalid newline mode {value!r}; use '', 'lf', 'crlf', or 'native'")


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileWrite",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def FileWrite(
    path: str,
    content: str,
    encoding: str = "utf-8",
    append: bool | str = False,
    newline: str = "",
) -> str:
    """Write content to a file.

    Args:
        path: File path. Relative paths resolve against %TEMP% (same default as Shell);
            absolute paths are recommended. Supports ~ and %ENV% expansion.
        content: Content to write.
        encoding: Text encoding (default utf-8).
        append: Append instead of overwrite.
        newline: Line endings: "" = content as-is (default), "lf" = \\n,
            "crlf" = \\r\\n, "native" = os.linesep.
    """
    p: Path | None = None
    try:
        p = _resolve_file_path(path)
        if p.exists() and p.is_dir():
            raise ToolError(f"FileWrite error: '{path}' is a directory — {_file_path_hint(path, p)}; pass a file path.")
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if _tobool(append) else "w"
        text = content
        target = _resolve_newline(newline)
        if target is not None:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            if target != "\n":
                text = text.replace("\n", target)
        with open(p, mode, encoding=encoding, newline="") as f:
            f.write(text)
        return f"Written {len(content)} chars to {p}"
    except ToolError:
        raise
    except Exception as e:
        where = f" — path '{path}' resolved to '{p}'" if p is not None else f" — path '{path}'"
        raise ToolError(f"FileWrite error: {e}{where}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileList",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileList(
    path: str = ".",
    show_hidden: bool | str = False,
    recursive: bool | str = False,
    full_paths: bool | str = True,
    limit: int = 100,
    offset: int = 0,
    sort_by: str = "name",
    newest_first: bool | str = False,
    pattern: str = "",
) -> str:
    """List directory contents with size and modification date.

    Args:
        path: Directory path. Relative paths resolve against %TEMP% (same default as
            Shell); absolute paths are recommended. Supports ~ and %ENV% expansion.
        show_hidden: Include hidden files/folders (dot-prefixed), default false.
        recursive: Recurse into subdirectories (default false).
        full_paths: Show full paths instead of names (default true).
        limit: Max entries to show (default 100; 0 = all).
        offset: Entries to skip after filtering/sorting (default 0).
        sort_by: Sort field: "name" (default), "mtime", or "size".
        newest_first: Reverse the sort order (mtime -> newest first, size -> largest
            first, name -> reverse alphabetical), default false.
        pattern: Optional case-insensitive filter: glob (*, ?, [...]) against the entry
            name (and relative path when it contains / or \\), or plain substring.
    """
    from tabulate import tabulate

    p: Path | None = None
    try:
        p = _resolve_file_path(path)
        if not p.is_dir():
            if not p.exists():
                raise ToolError(
                    f"Not a directory: {path} — {_file_path_hint(path, p, directory=True)} — path does not exist."
                )
            raise ToolError(
                f"Not a directory: {path} — {_file_path_hint(path, p, directory=True)} — it is a file, not a directory."
            )

        show_hidden_flag = _tobool(show_hidden)
        recursive_flag = _tobool(recursive)
        full_paths_flag = _tobool(full_paths)
        newest_first_flag = _tobool(newest_first)
        sort_key = str(sort_by).strip().lower()
        if sort_key not in _FILE_SORT_FIELDS:
            raise ToolError(f"FileList error: invalid sort_by {sort_by!r}; use one of: {', '.join(_FILE_SORT_FIELDS)}")
        try:
            limit_n = max(0, int(limit))
            offset_n = max(0, int(offset))
        except (TypeError, ValueError):
            raise ToolError(
                f"FileList error: limit/offset must be non-negative integers (got limit={limit!r}, offset={offset!r})"
            ) from None
        pattern_text = "" if pattern is None else str(pattern).strip()

        raw_items = p.rglob("*") if recursive_flag else p.iterdir()
        entries: list[dict] = []
        for item in raw_items:
            try:
                rel = item.relative_to(p)
            except ValueError:
                rel = Path(item.name)
            if not show_hidden_flag and any(part.startswith(".") for part in rel.parts):
                continue
            if pattern_text and not _match_file_pattern(pattern_text, item.name, rel):
                continue
            try:
                st = item.stat()
                size = st.st_size
                mtime = st.st_mtime
            except Exception:
                size = None
                mtime = None
            try:
                is_dir = item.is_dir()
            except Exception:
                is_dir = False
            entries.append(
                {"item": item, "rel": rel, "name": item.name, "is_dir": is_dir, "size": size, "mtime": mtime}
            )

        if sort_key == "mtime":
            entries.sort(
                key=lambda e: (
                    e["mtime"] if e["mtime"] is not None else float("-inf"),
                    e["name"].lower(),
                    e["rel"].as_posix().lower(),
                )
            )
        elif sort_key == "size":
            entries.sort(
                key=lambda e: (
                    e["size"] if e["size"] is not None else -1,
                    e["name"].lower(),
                    e["rel"].as_posix().lower(),
                )
            )
        else:
            entries.sort(key=lambda e: (e["name"].lower(), e["rel"].as_posix().lower()))
        if newest_first_flag:
            entries.reverse()

        total = len(entries)
        scope = "recursive" if recursive_flag else "top-level"
        if total == 0:
            if pattern_text:
                return (
                    f"No entries matching pattern {pattern_text!r} in {p} "
                    f"({scope}; pattern is case-insensitive glob or substring)."
                )
            return "Directory is empty."

        start = offset_n
        if start >= total:
            return (
                f"[dir: {p}; entries: {total}; offset {offset_n} is past end — "
                f"use offset 0..{total - 1}; sort={sort_key}{' desc' if newest_first_flag else ' asc'}; "
                f"scope={scope}]"
            )
        end = total if limit_n == 0 else min(total, start + limit_n)
        rows = []
        for e in entries[start:end]:
            name = str(e["item"]) if full_paths_flag else str(e["rel"])
            if e["size"] is None:
                size_str = "?"
            elif e["is_dir"]:
                size_str = "<DIR>"
            elif e["size"] < 1024:
                size_str = f"{e['size']}B"
            elif e["size"] < 1048576:
                size_str = f"{e['size'] // 1024}KB"
            else:
                size_str = f"{e['size'] // 1048576}MB"
            mtime_str = datetime.fromtimestamp(e["mtime"]).strftime("%Y-%m-%d %H:%M") if e["mtime"] is not None else "?"
            rows.append(["DIR" if e["is_dir"] else "FILE", name, size_str, mtime_str])

        header = "Path" if full_paths_flag else "Name"
        meta = (
            f"[dir: {p}; entries: {total}; showing {start + 1}-{end} of {total}; "
            f"sort={sort_key}{' desc' if newest_first_flag else ' asc'}; scope={scope}"
        )
        if pattern_text:
            meta += f"; pattern={pattern_text!r}"
        meta += "]"
        out = meta + "\n" + tabulate(rows, headers=["Type", header, "Size", "Modified"], tablefmt="simple")
        if end < total:
            out += f"\n[... {total - end} more; next offset={end}]"
        return out
    except ToolError:
        raise
    except Exception as e:
        where = f" — path '{path}' resolved to '{p}'" if p is not None else f" — path '{path}'"
        raise ToolError(f"FileList error: {e}{where}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileSearch",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileSearch(pattern: str, path: str = ".", recursive: bool | str = False, limit: int = 50) -> str:
    """Search files by name pattern.

    Args:
        pattern: Glob pattern (e.g. '*.py', 'report*').
        path: Root directory to search. Relative paths resolve against %TEMP%
            (same default as Shell); absolute paths are recommended.
        recursive: Search subdirectories (default false; opt-in).
        limit: Max results to show (default 50; 0 = all).
    """
    p: Path | None = None
    try:
        p = _resolve_file_path(path)
        if not p.is_dir():
            if not p.exists():
                raise ToolError(
                    f"Not a directory: {path} — {_file_path_hint(path, p, directory=True)} — path does not exist."
                )
            raise ToolError(
                f"Not a directory: {path} — {_file_path_hint(path, p, directory=True)} — it is a file, not a directory."
            )
        recursive_flag = _tobool(recursive)
        limit_n = max(0, int(limit))
        matches = sorted(p.rglob(pattern) if recursive_flag else p.glob(pattern))
        scope = "recursive" if recursive_flag else "non-recursive"

        if not matches:
            hint = "" if recursive_flag else "; pass recursive=true to search subdirectories"
            return f"No files matching '{pattern}' in {p} ({scope}{hint})"

        lines = []
        for m in matches[:limit_n]:
            try:
                size = m.stat().st_size
                lines.append(f"  {m} ({size} bytes)")
            except Exception:
                lines.append(f"  {m}")

        suffix = f"; showing first {limit_n}" if len(matches) > limit_n else ""
        return f"Found {len(matches)} files ({scope}{suffix}):\n" + "\n".join(lines)
    except ToolError:
        raise
    except Exception as e:
        where = f" — path '{path}' resolved to '{p}'" if p is not None else f" — path '{path}'"
        raise ToolError(f"FileSearch error: {e}{where}") from e


# ========================== FILE TRANSFER (BINARY) =========================


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileDownload",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileDownload(path: str) -> str:
    """Download a file as base64-encoded content. Use for binary files.

    Args:
        path: File path to download.
    """
    p: Path | None = None
    try:
        p = _resolve_file_path(path)
        if not p.exists():
            raise ToolError(f"File not found: {path} — {_file_path_hint(path, p)}")
        if p.is_dir():
            raise ToolError(
                f"FileDownload error: '{path}' is a directory — {_file_path_hint(path, p)}; pass a file path."
            )
        data = p.read_bytes()
        b64 = base64.b64encode(data).decode()
        return f"base64:{len(data)}bytes:{b64}"
    except ToolError:
        raise
    except Exception as e:
        where = f" — path '{path}' resolved to '{p}'" if p is not None else f" — path '{path}'"
        raise ToolError(f"FileDownload error: {e}{where}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileUpload",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def FileUpload(path: str, data_base64: str) -> str:
    """Upload a file from base64-encoded content. Use for binary files.

    Args:
        path: Destination file path.
        data_base64: Base64-encoded file content.
    """
    try:
        max_b64_size = 100 * 1024 * 1024  # ~75MB decoded
        if len(data_base64) > max_b64_size:
            raise ToolError("FileUpload error: data exceeds maximum size (100MB base64)")
        p = _resolve_file_path(path)
        if p.exists() and p.is_dir():
            raise ToolError(
                f"FileUpload error: '{path}' is a directory — {_file_path_hint(path, p)}; pass a file path."
            )
        p.parent.mkdir(parents=True, exist_ok=True)
        data = base64.b64decode(data_base64, validate=True)
        p.write_bytes(data)
        return f"Written {len(data)} bytes to {p}"
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"FileUpload error: {e} — path '{path}'") from e


# ============================== REGISTRY ===================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="RegRead",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def RegRead(key: str, value_name: str) -> str:
    """Read a Windows registry value.

    Args:
        key: Registry key path, e.g. "HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion".
        value_name: Name of the value to read.
    """
    try:
        return registry.reg_read(key, value_name)
    except Exception as e:
        raise ToolError(f"RegRead error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="RegWrite",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def RegWrite(key: str, value_name: str, data: str, reg_type: str = "REG_SZ") -> str:
    """Write a Windows registry value.

    Args:
        key: Registry key path, e.g. "HKCU\\SOFTWARE\\MyApp".
        value_name: Name of the value to write.
        data: Value data. For REG_DWORD/REG_QWORD pass as string number. For REG_MULTI_SZ use | separator.
        reg_type: Registry type: REG_SZ, REG_EXPAND_SZ, REG_DWORD, REG_QWORD, REG_BINARY, REG_MULTI_SZ.
    """
    try:
        return registry.reg_write(key, value_name, data, reg_type)
    except Exception as e:
        raise ToolError(f"RegWrite error: {e}") from e


# ============================= SERVICES ====================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="ServiceList",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def ServiceList(filter: str = "") -> str:
    """List Windows services.

    Args:
        filter: Filter by service name or display name (substring match).
    """
    try:
        return services.service_list(filter)
    except Exception as e:
        raise ToolError(f"ServiceList error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="ServiceStart",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def ServiceStart(name: str) -> str:
    """Start a Windows service.

    Args:
        name: Service name.
    """
    try:
        return services.service_start(name)
    except Exception as e:
        raise ToolError(f"ServiceStart error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="ServiceStop",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def ServiceStop(name: str) -> str:
    """Stop a Windows service.

    Args:
        name: Service name.
    """
    try:
        return services.service_stop(name)
    except Exception as e:
        raise ToolError(f"ServiceStop error: {e}") from e


# ========================= SCHEDULED TASKS =================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="TaskList",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def TaskList(filter: str = "") -> str:
    """List Windows scheduled tasks.

    Args:
        filter: Filter by task name (substring match).
    """
    try:
        return services.task_list(filter)
    except Exception as e:
        raise ToolError(f"TaskList error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="TaskCreate",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def TaskCreate(name: str, command: str, schedule: str) -> str:
    """Create a Windows scheduled task.

    Args:
        name: Task name.
        command: Command to execute.
        schedule: Schedule type (ONCE, DAILY, WEEKLY, MONTHLY, ONSTART, ONLOGON, ONIDLE).
    """
    try:
        return services.task_create(name, command, schedule)
    except Exception as e:
        raise ToolError(f"TaskCreate error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="TaskDelete",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def TaskDelete(name: str) -> str:
    """Delete a Windows scheduled task.

    Args:
        name: Task name.
    """
    try:
        return services.task_delete(name)
    except Exception as e:
        raise ToolError(f"TaskDelete error: {e}") from e


# ============================= NETWORK =====================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="Ping",
        readOnlyHint=True,
        openWorldHint=True,
    )
)
def Ping(host: str, count: int = 4) -> str:
    """Ping a host.

    Args:
        host: Hostname or IP address.
        count: Number of ping requests (default 4).
    """
    try:
        return network.ping(host, count)
    except Exception as e:
        raise ToolError(f"Ping error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="PortCheck",
        readOnlyHint=True,
        openWorldHint=True,
    )
)
def PortCheck(host: str, port: int, timeout: float = 5.0) -> str:
    """Check if a TCP port is open.

    Args:
        host: Hostname or IP address.
        port: Port number.
        timeout: Connection timeout in seconds (default 5).
    """
    try:
        return network.port_check(host, port, timeout)
    except Exception as e:
        raise ToolError(f"PortCheck error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="NetConnections",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def NetConnections(filter: str = "", limit: int = 50) -> str:
    """List network connections.

    Args:
        filter: Filter connections by local/remote address, status, or PID.
        limit: Maximum number of connections to return (default 50).
    """
    try:
        return network.net_connections(filter, limit=limit)
    except Exception as e:
        raise ToolError(f"NetConnections error: {e}") from e


# ============================ EVENT LOG ====================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="EventLog",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def EventLog(log_name: str = "System", count: int = 20, level: str = "") -> str:
    """Read Windows Event Log entries.

    Args:
        log_name: Log name (System, Application, Security, etc.).
        count: Number of entries to retrieve (default 20).
        level: Filter by level: critical, error, warning, information, verbose.
    """
    try:
        return services.event_log(log_name, count, level)
    except Exception as e:
        raise ToolError(f"EventLog error: {e}") from e


# ============================== OCR ========================================


@mcp.tool(
    annotations=ToolAnnotations(
        title="OCR",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def OCR(
    left: int = 0,
    top: int = 0,
    right: int = 0,
    bottom: int = 0,
    lang: str = "eng",
) -> str:
    """Extract text from screen using OCR. Captures a region or the full screen.

    Uses pytesseract if available, falls back to Windows built-in OCR engine.

    Args:
        left: Left edge of region (0 = full screen).
        top: Top edge of region.
        right: Right edge of region.
        bottom: Bottom edge of region.
        lang: OCR language for pytesseract (default 'eng').
    """
    try:
        region = {}
        if left or top or right or bottom:
            region = {"left": left, "top": top, "right": right, "bottom": bottom}
        text = ocr.run_ocr(**region, lang=lang) if region else ocr.run_ocr(lang=lang)
        if not text:
            return "(no text detected)"
        return text
    except Exception as e:
        raise ToolError(f"OCR error: {e}") from e


# ========================== SCREEN RECORDING ===============================


@mcp.tool(
    annotations=ToolAnnotations(
        title="ScreenRecord",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def ScreenRecord(
    duration: float = 3.0,
    fps: int = 5,
    left: int = 0,
    top: int = 0,
    right: int = 0,
    bottom: int = 0,
    max_width: int = 800,
) -> list:
    """Record the screen and return an animated GIF.

    Args:
        duration: Recording length in seconds (default 3, max 10).
        fps: Frames per second (default 5, max 10).
        left: Left edge of capture region (0 = full screen).
        top: Top edge of capture region.
        right: Right edge of capture region.
        bottom: Bottom edge of capture region.
        max_width: Max width of output GIF (default 800).
    """
    try:
        duration = min(max(duration, 0.1), 10.0)
        fps = min(max(fps, 1), 10)
        region = {}
        if left or top or right or bottom:
            region = {"left": left, "top": top, "right": right, "bottom": bottom}
        b64 = recording.record_screen(duration=duration, fps=fps, max_width=max_width, **region)
        size_kb = (len(b64) * 3 // 4) // 1024
        return [
            ImageContent(type="image", data=b64, mimeType="image/gif"),
            TextContent(
                type="text",
                text=f"Recorded {duration}s at {fps}fps ({size_kb}KB GIF)",
            ),
        ]
    except Exception as e:
        raise ToolError(f"ScreenRecord error: {e}") from e


# ======================== ANNOTATED SNAPSHOT ===============================


@mcp.tool(
    annotations=ToolAnnotations(
        title="AnnotatedSnapshot",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def AnnotatedSnapshot(
    max_elements: int = 30,
    quality: int = 75,
    max_width: int = 0,
) -> list:
    """Take a screenshot with numbered labels on interactive UI elements.

    Draws red rectangles and white numbered labels on each interactive element,
    making it easy for AI agents to identify click targets visually.

    Args:
        max_elements: Maximum number of elements to annotate (default 30).
        quality: JPEG quality 1-100 (default 75).
        max_width: Max image width in pixels. 0=native resolution (default).
    """
    try:
        import io

        from PIL import ImageDraw, ImageFont, ImageGrab

        # Take screenshot (auto-reconnect session if grab fails)
        try:
            img = ImageGrab.grab()
        except Exception as screenshot_error:
            reconnect_result = _ensure_session_connected()
            if reconnect_result is not None:
                raise ToolError(f"AnnotatedSnapshot error: {screenshot_error}") from screenshot_error
            try:
                img = ImageGrab.grab()
            except Exception as retry_error:
                raise ToolError(f"AnnotatedSnapshot error (after session reconnect): {retry_error}") from retry_error
        native_width = img.width
        if max_width > 0 and img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, int(img.height * ratio)))

        # Get interactive elements
        elements = desktop.get_interactive_elements()
        if not elements:
            # Return screenshot with no annotations
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            b64 = base64.b64encode(buf.getvalue()).decode()
            return [
                ImageContent(type="image", data=b64, mimeType="image/jpeg"),
                TextContent(type="text", text="No interactive elements found."),
            ]

        draw = ImageDraw.Draw(img)

        # Try to get a font
        try:
            font = ImageFont.truetype("arial.ttf", 14)
        except Exception:
            font = ImageFont.load_default()

        # Scale factor if image was resized
        scale = img.width / native_width if img.width != native_width else 1.0

        element_lines = []
        for el in elements[:max_elements]:
            idx = el["index"]
            r = el["rect"]
            x1 = int(r["left"] * scale)
            y1 = int(r["top"] * scale)
            x2 = int(r["right"] * scale)
            y2 = int(r["bottom"] * scale)

            # Draw red rectangle
            draw.rectangle([x1, y1, x2, y2], outline="red", width=2)

            # Draw label background + number
            label = str(idx)
            bbox = font.getbbox(label)
            lw = bbox[2] - bbox[0] + 6
            lh = bbox[3] - bbox[1] + 4
            draw.rectangle([x1, y1 - lh - 2, x1 + lw, y1 - 2], fill="red")
            draw.text((x1 + 3, y1 - lh - 1), label, fill="white", font=font)

            # Build text description
            cx = (r["left"] + r["right"]) // 2
            cy = (r["top"] + r["bottom"]) // 2
            name = el["text"] or el["class"]
            element_lines.append(f"  [{idx}] {name} — center ({cx},{cy})")

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        b64 = base64.b64encode(buf.getvalue()).decode()

        text_summary = f"**Annotated {len(element_lines)} elements:**\n" + "\n".join(element_lines)
        return [
            ImageContent(type="image", data=b64, mimeType="image/jpeg"),
            TextContent(type="text", text=text_summary),
        ]
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"AnnotatedSnapshot error: {e}") from e


# ================================ Task Management ================================


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def CancelTask(task_id: str) -> str:
    """Cancel a running or pending task by its task ID.

    Args:
        task_id: The task ID returned when the tool was invoked (e.g. from [task:abc123]).
    """
    result = task_manager.cancel_task(task_id)
    if "error" in result:
        raise ToolError(f"Cancel failed: {result['error']}")
    return f"Cancelled task {task_id} ({result['tool_name']})"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def GetTaskStatus(task_id: str = "") -> str:
    """Get status of a specific task or list recent tasks.

    Args:
        task_id: If provided, get status of this task. If empty, list recent tasks.
    """
    import json

    if task_id:
        info = task_manager.get_task(task_id)
        if info is None:
            raise ToolError(f"Task {task_id} not found")
        return json.dumps(info, indent=2)
    tasks = task_manager.list_tasks()
    if not tasks:
        return "No tasks in history."
    lines = ["Recent tasks:"]
    for t in tasks[:20]:
        dur = f" ({t['duration']}s)" if t["duration"] is not None else ""
        err = f" — {t['error']}" if t.get("error") else ""
        lines.append(f"  [{t['task_id']}] {t['tool_name']} → {t['status']}{dur}{err}")
    return "\n".join(lines)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def GetRunningTasks() -> str:
    """List all currently running and pending tasks."""

    running = task_manager.list_tasks("running")
    pending = task_manager.list_tasks("pending")
    all_active = running + pending
    if not all_active:
        return "No active tasks."
    lines = [f"Active tasks ({len(all_active)}):"]
    for t in all_active:
        dur = f" ({t['duration']}s)" if t["duration"] is not None else ""
        lines.append(f"  [{t['task_id']}] {t['tool_name']} [{t['category']}] {t['status']}{dur}")
    return "\n".join(lines)


# ====================== Apply task manager wrapping ========================


def _get_registered_tools() -> dict[str, object]:
    """Return tool-name -> tool object map across fastmcp 2.x/3.x internals."""
    # fastmcp 2.x
    tool_mgr = getattr(mcp, "_tool_manager", None)
    tools = getattr(tool_mgr, "_tools", None)
    if isinstance(tools, dict):
        return tools

    # fastmcp 3.x
    provider = getattr(mcp, "_local_provider", None)
    components = getattr(provider, "_components", None)
    if isinstance(components, dict):
        out: dict[str, object] = {}
        for comp_key, comp in components.items():
            if not isinstance(comp_key, str) or not comp_key.startswith("tool:"):
                continue
            name = getattr(comp, "name", None)
            if not isinstance(name, str) or not name:
                name = comp_key.split(":", 1)[1].split("@", 1)[0]
            out[name] = comp
        return out

    raise RuntimeError("Unsupported fastmcp internals: cannot locate registered tools")


def _remove_tool(name: str) -> None:
    """Remove a tool by name across fastmcp 2.x/3.x internals."""
    # fastmcp 2.x
    tool_mgr = getattr(mcp, "_tool_manager", None)
    tools = getattr(tool_mgr, "_tools", None)
    if isinstance(tools, dict):
        tools.pop(name, None)
        return

    # fastmcp 3.x
    provider = getattr(mcp, "_local_provider", None)
    components = getattr(provider, "_components", None)
    if isinstance(components, dict):
        keys_to_remove = [
            k
            for k, v in components.items()
            if isinstance(k, str)
            and k.startswith("tool:")
            and ((getattr(v, "name", None) == name) or k.split(":", 1)[1].split("@", 1)[0] == name)
        ]
        for k in keys_to_remove:
            components.pop(k, None)
        return


def _wrap_all_tools():
    """Wrap all registered MCP tools with task manager for error resilience + concurrency."""
    # Skip wrapping the task management tools themselves
    skip = {"CancelTask", "GetTaskStatus", "GetRunningTasks"}
    for name, tool in _get_registered_tools().items():
        if name in skip:
            continue
        original_fn = getattr(tool, "fn", None)
        if callable(original_fn):
            tool.fn = task_manager.wrap_sync_tool(name, original_fn)


_wrap_all_tools()


def _param_explicit(ctx: click.Context, name: str) -> bool:
    src = ctx.get_parameter_source(name)
    return src in {ParameterSource.COMMANDLINE, ParameterSource.ENVIRONMENT}


def _choose_value(ctx: click.Context, name: str, cli_value, config_value, default_value):
    if _param_explicit(ctx, name):
        return cli_value
    if config_value is not None:
        return config_value
    return default_value


def _apply_tool_filter(enabled_tools: set[str]) -> None:
    for tool_name in list(_get_registered_tools().keys()):
        if tool_name not in enabled_tools:
            _remove_tool(tool_name)


# ================================== CLI ====================================


@click.group(invoke_without_command=True)
@click.option("--transport", default="streamable-http", type=click.Choice(["stdio", "streamable-http"]))
@click.option("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1; use 0.0.0.0 for remote access)")
@click.option("--port", default=8090, type=int)
@click.option("--reload", is_flag=True, default=False, help="Enable hot reload (streamable-http only)")
@click.option("--debug", is_flag=True, default=False, help="Enable detailed debug logging")
@click.option("--auth-key", default=None, envvar="WINREMOTE_AUTH_KEY", help="API key for authentication")
@click.option(
    "--allow-insecure-remote",
    is_flag=True,
    default=False,
    help="Allow non-loopback HTTP bind without auth (dangerous; not recommended)",
)
@click.option("--config", default=None, help="Path to winremote.toml config file")
@click.option(
    "--enable-all",
    is_flag=True,
    default=False,
    help="Enable all tools including high-risk Tier 3 tools (backward-compatible)",
)
@click.option("--enable-tier3", is_flag=True, default=False, help="Enable tier3 destructive tools")
@click.option("--disable-tier2", is_flag=True, default=False, help="Disable tier2 interactive tools")
@click.option("--tools", default="", help="Comma-separated tools to enable (highest precedence)")
@click.option("--exclude-tools", default="", help="Comma-separated tools to disable")
@click.option("--ip-allowlist", default="", help="Comma-separated IPs/CIDRs allowed to access HTTP transport")
@click.option("--ssl-certfile", default=None, help="Path to SSL certificate file for HTTPS")
@click.option("--ssl-keyfile", default=None, help="Path to SSL private key file for HTTPS")
@click.option("--oauth-client-id", default=None, envvar="WINREMOTE_OAUTH_CLIENT_ID", help="OAuth client ID whitelist")
@click.option("--oauth-client-secret", default=None, envvar="WINREMOTE_OAUTH_CLIENT_SECRET", help="OAuth client secret")
@click.pass_context
def cli(
    ctx,
    transport: str,
    host: str,
    port: int,
    reload: bool,
    debug: bool,
    auth_key: str | None,
    allow_insecure_remote: bool,
    config: str | None,
    enable_all: bool,
    enable_tier3: bool,
    disable_tier2: bool,
    tools: str,
    exclude_tools: str,
    ip_allowlist: str,
    ssl_certfile: str | None,
    ssl_keyfile: str | None,
    oauth_client_id: str | None,
    oauth_client_secret: str | None,
):
    """Start the winremote MCP server."""
    if ctx.invoked_subcommand is not None:
        return  # subcommand will handle it

    config_path = discover_config_path(config)
    cfg = load_config(config_path)

    host = _choose_value(ctx, "host", host, cfg.server.host, "127.0.0.1")
    port = int(_choose_value(ctx, "port", port, cfg.server.port, 8090))
    auth_key = _choose_value(ctx, "auth_key", auth_key, cfg.server.auth_key, None)
    allow_insecure_remote = bool(
        _choose_value(
            ctx,
            "allow_insecure_remote",
            allow_insecure_remote,
            cfg.server.allow_insecure_remote,
            False,
        )
    )
    ssl_certfile = _choose_value(ctx, "ssl_certfile", ssl_certfile, cfg.server.ssl_certfile, None)
    ssl_keyfile = _choose_value(ctx, "ssl_keyfile", ssl_keyfile, cfg.server.ssl_keyfile, None)
    oauth_client_id = _choose_value(ctx, "oauth_client_id", oauth_client_id, cfg.security.oauth_client_id, None)
    oauth_client_secret = _choose_value(
        ctx,
        "oauth_client_secret",
        oauth_client_secret,
        cfg.security.oauth_client_secret,
        None,
    )

    enable_tier3 = bool(_choose_value(ctx, "enable_tier3", enable_tier3, cfg.security.enable_tier3, False))
    disable_tier2 = bool(_choose_value(ctx, "disable_tier2", disable_tier2, cfg.security.disable_tier2, False))

    cli_tools = parse_tool_csv(tools)
    cli_excluded = parse_tool_csv(exclude_tools)
    cli_allowlist = parse_tool_csv(ip_allowlist)

    selected_tools = cli_tools if _param_explicit(ctx, "tools") else cfg.tools.enable
    excluded_tools = cli_excluded if _param_explicit(ctx, "exclude_tools") else cfg.tools.exclude
    allowlist_entries = cli_allowlist if _param_explicit(ctx, "ip_allowlist") else cfg.security.ip_allowlist

    configured_oauth = bool(oauth_client_id and oauth_client_secret)
    if (
        transport != "stdio"
        and not is_loopback_bind_host(host)
        and not (auth_key or configured_oauth)
        and not allow_insecure_remote
    ):
        raise click.ClickException(
            "Refusing to bind HTTP transport to a non-loopback address without authentication. "
            "Use --auth-key, bind to 127.0.0.1, or pass --allow-insecure-remote to acknowledge the risk."
        )

    if (oauth_client_id or oauth_client_secret) and not (oauth_client_id and oauth_client_secret):
        raise click.ClickException("OAuth requires both --oauth-client-id and --oauth-client-secret.")

    enabled_tools = resolve_enabled_tools(
        enable_tier3=enable_tier3,
        disable_tier2=disable_tier2,
        enable_all=enable_all,
        explicit_tools=selected_tools,
        exclude_tools=excluded_tools,
    )

    exposed_tier3 = enabled_tools & TOOL_TIERS["tier3"]
    if (
        transport != "stdio"
        and not is_loopback_bind_host(host)
        and not (auth_key or configured_oauth)
        and exposed_tier3
    ):
        # Tier 3 includes Shell (arbitrary PowerShell), FileWrite, RegWrite, etc.
        # Exposing them on a non-loopback bind without authentication is
        # equivalent to publishing pre-auth remote code execution. Refuse even
        # when --allow-insecure-remote is set: that flag is for trusted-LAN
        # read/interactive access, not for RCE-capable tools.
        sample = ", ".join(sorted(exposed_tier3)[:5])
        raise click.ClickException(
            "Refusing to expose Tier 3 tools (" + sample + ", ...) on a "
            "non-loopback bind without authentication. Add --auth-key, "
            "configure OAuth, bind to 127.0.0.1, or exclude Tier 3 tools "
            "(drop --enable-tier3/--enable-all, or use --exclude-tools)."
        )

    _apply_tool_filter(enabled_tools)
    enabled_tiers = get_tier_names(enabled_tools)

    # ---- OAuth setup ----
    oauth_store = None
    oauth_validator = None
    use_oauth = bool(oauth_client_id or oauth_client_secret)

    if use_oauth and transport != "stdio":
        from winremote.oauth import OAuthStore, build_oauth_routes, validate_oauth_token

        oauth_store = OAuthStore()
        scheme = "https" if (ssl_certfile and ssl_keyfile) else "http"
        issuer = f"{scheme}://{host}:{port}"

        routes = build_oauth_routes(
            store=oauth_store,
            issuer=issuer,
            configured_client_id=oauth_client_id,
            configured_client_secret=oauth_client_secret,
        )
        for path, (handler, methods) in routes.items():
            mcp.custom_route(path, methods=methods)(handler)

        oauth_validator = lambda tok: validate_oauth_token(oauth_store, tok)  # noqa: E731

    # ---- Middleware ----
    middleware: list[Middleware] = []

    if allowlist_entries:
        allowlist_networks = parse_ip_allowlist(allowlist_entries)
        middleware.append(Middleware(IPAllowlistMiddleware, allowlist=allowlist_networks))

    if auth_key:
        from winremote.auth import AuthKeyMiddleware

        middleware.append(Middleware(AuthKeyMiddleware, auth_key=auth_key, oauth_validator=oauth_validator))
    elif oauth_validator:
        from winremote.auth import OAuthOnlyMiddleware

        middleware.append(Middleware(OAuthOnlyMiddleware, oauth_validator=oauth_validator))

    import logging

    if debug:
        logging.basicConfig(level=logging.DEBUG)
        logging.getLogger("winremote").setLevel(logging.DEBUG)

    class BannerFilter(logging.Filter):
        """Inject our banner after uvicorn's 'Application startup complete' log."""

        _shown = False

        def filter(self, record):
            if os.environ.get("WINREMOTE_QUIET") in {"1", "true", "yes"}:
                return True
            if not self._shown and "Application startup complete" in record.getMessage():
                self._shown = True
                auth_line = "[auth ON]" if (auth_key or use_oauth) else "[no auth]"
                ssl_line = "[https ON]" if (ssl_certfile and ssl_keyfile) else ""
                oauth_line = "[oauth ON]" if use_oauth else ""
                bind_line = f"[{host}:{port}]"
                tiers_line = f"[tiers: {','.join(enabled_tiers)}]"
                tools_line = f"[tools: {len(enabled_tools)}/{len(ALL_TOOLS)}]"
                pad = " " * 10  # align with uvicorn log text
                ver_line = f"winremote-mcp v{__version__}"
                lines = [
                    f"{pad}+----------------------------------+",
                    f"{pad}|  {ver_line:<32s}|",
                    f"{pad}|  by dddabtc                      |",
                    f"{pad}|  github.com/dddabtc              |",
                    f"{pad}|  {auth_line:<32s}|",
                    *([f"{pad}|  {ssl_line:<32s}|"] if ssl_line else []),
                    *([f"{pad}|  {oauth_line:<32s}|"] if oauth_line else []),
                    f"{pad}|  {bind_line:<32s}|",
                    f"{pad}|  {tiers_line:<16s}{tools_line:<16s}|",
                    f"{pad}+----------------------------------+",
                ]
                if host == "0.0.0.0" and not (auth_key or use_oauth):
                    lines.append(f"{pad}  WARNING: open to network without auth!")
                    lines.append(f"{pad}  Use --auth-key for security.")
                if enable_all:
                    lines.append(f"{pad}  INFO: High-risk Tier 3 tools enabled!")
                print("\n" + "\n".join(lines) + "\n", flush=True)
            return True

    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        logging.getLogger("uvicorn.error").addFilter(BannerFilter())
        run_kwargs: dict[str, object] = dict(transport="streamable-http", host=host, port=port)
        if middleware:
            run_kwargs["middleware"] = middleware
        if platform.system() == "Windows":
            os.environ.setdefault("NO_COLOR", "1")
        uvicorn_args = {}
        if reload:
            uvicorn_args["reload"] = True
        if debug:
            uvicorn_args["log_level"] = "debug"
        if ssl_certfile and ssl_keyfile:
            uvicorn_args["ssl_certfile"] = ssl_certfile
            uvicorn_args["ssl_keyfile"] = ssl_keyfile
        if uvicorn_args:
            run_kwargs[_fastmcp_uvicorn_config_kwarg(mcp)] = uvicorn_args
        mcp.run(**run_kwargs)


@cli.command()
def install():
    """Create a Windows scheduled task for auto-start."""
    import getpass
    import os

    username = getpass.getuser()

    # Create start_mcp.bat for Chinese Windows compatibility
    python_exe = subprocess.run(["where", "python"], capture_output=True, text=True).stdout.strip().split("\n")[0]
    bat_content = f"""@echo off
rem winremote-mcp startup script with UTF-8 encoding for Chinese Windows
set PYTHONIOENCODING=utf-8
"{python_exe}" -m winremote %*
"""

    # Write batch file to user's profile directory
    user_profile = os.environ.get("USERPROFILE", ".")
    bat_path = os.path.join(user_profile, "start_mcp.bat")

    try:
        with open(bat_path, "w", encoding="utf-8") as f:
            f.write(bat_content)
        click.echo(f"[OK] Created startup script: {bat_path}")
    except Exception as e:
        click.echo(f"[ERROR] Failed to create startup script: {e}")
        return

    # Create scheduled task using the batch file
    try:
        result = subprocess.run(
            ["schtasks", "/Create", "/SC", "ONSTART", "/TN", "WinRemoteMCP", "/TR", bat_path, "/RU", username, "/F"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            click.echo("[OK] Scheduled task 'WinRemoteMCP' created for auto-start.")
            click.echo("The server will start automatically on system boot.")
            click.echo("Note: Uses start_mcp.bat for Chinese Windows compatibility.")
        else:
            click.echo(f"[ERROR] Failed to create task:\n{result.stderr or result.stdout}")
    except Exception as e:
        click.echo(f"[ERROR] Error: {e}")


@cli.command()
def uninstall():
    """Remove the WinRemoteMCP scheduled task."""
    import os

    try:
        result = subprocess.run(
            ["schtasks", "/Delete", "/TN", "WinRemoteMCP", "/F"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            click.echo("[OK] Scheduled task 'WinRemoteMCP' removed.")
        else:
            click.echo(f"[ERROR] Failed to remove task:\n{result.stderr or result.stdout}")
    except Exception as e:
        click.echo(f"[ERROR] Error: {e}")

    # Also remove the batch file
    user_profile = os.environ.get("USERPROFILE", ".")
    bat_path = os.path.join(user_profile, "start_mcp.bat")
    try:
        if os.path.exists(bat_path):
            os.remove(bat_path)
            click.echo(f"[OK] Removed startup script: {bat_path}")
    except Exception as e:
        click.echo(f"[ERROR] Failed to remove startup script: {e}")


@cli.command()
def health():
    """Print health status JSON."""
    import json

    click.echo(json.dumps({"status": "ok", "version": __version__}))


if __name__ == "__main__":
    cli()
