"""winremote-mcp — CLI entry point and MCP tool definitions."""

from __future__ import annotations

import base64
import html
import inspect
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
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
from winremote.taskmanager import TaskStatus, normalize_task_id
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


# ============================== Shell helpers ==============================

_SHELL_BACKENDS = ("ps", "ps7", "cmd")
_PS_SHELL_FLAGS = ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
_PS_UTF8_DEFAULTS_PRELUDE = (
    # Switch console output to UTF-8 as well: the cmdlet defaults below only
    # control file encodings, while console output would otherwise keep the
    # legacy code page (e.g. CP866) and drop CJK/emoji/typographic characters.
    "chcp 65001 > $null; "
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "$PSDefaultParameterValues['Out-File:Encoding']='utf8'; "
    "$PSDefaultParameterValues['Set-Content:Encoding']='utf8'; "
    "$PSDefaultParameterValues['Add-Content:Encoding']='utf8'; "
    "$PSDefaultParameterValues['Get-Content:Encoding']='utf8'; "
)
# PowerShell's own exit code is 0/1 for native failures; propagate the real
# exit code left in $LASTEXITCODE by the command (e.g. `cmd /c "exit 5"` -> 5).
# Commands that end with `exit N` or throw/terminate keep their own behaviour.
_PS_EXIT_CODE_POSTLUDE = "\nif ($LASTEXITCODE -ne $null -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
_PS_MAJOR_CACHE: dict[str, int] = {}
_CLIXML_STREAM_RE = re.compile(r'<S S="([^"]+)">(.*?)</S>', re.DOTALL)
_CLIXML_ESCAPE_RE = re.compile(r"_x([0-9a-fA-F]{4})_")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _shell_is_windows() -> bool:
    return os.name == "nt"


def _console_output_cp():
    """Return the shared console output code page as a Python codec name."""
    # Children with redirected stdout emit text in the shared console's
    # output code page; [Console]::OutputEncoding set inside a command
    # persists there across Shell calls.
    try:
        import ctypes

        cp = ctypes.windll.kernel32.GetConsoleOutputCP()
        if cp:
            return "utf-8" if cp == 65001 else "cp%d" % cp
    except Exception:
        pass
    return None


def _decode_win(data, hint=None) -> str:
    """Decode subprocess output bytes without losing non-UTF-8 text."""
    if not data:
        return ""
    if isinstance(data, str):
        return data
    # 1) clean UTF-8 always wins
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    # 2) console code page hint: strict first...
    if hint:
        try:
            return data.decode(hint)
        except (UnicodeDecodeError, LookupError):
            pass
        # ...then near-miss: a few unknown bytes are kept as \xNN hex escapes.
        try:
            s = data.decode(hint, errors="backslashreplace")
            if s.count("\\x") <= 8:
                return s
        except (LookupError, UnicodeDecodeError):
            pass
    # 3) blind fallbacks
    for enc in ("cp866", "cp1251"):
        if enc == hint:
            continue
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    # 4) last resort: fewest escapes, unknown bytes as \xNN
    best = None
    for enc in ("utf-8", "cp866", "cp1251") + ((hint,) if hint else ()):
        try:
            s = data.decode(enc, errors="backslashreplace")
        except (LookupError, UnicodeDecodeError):
            continue
        n = s.count("\\x")
        if best is None or n < best[0]:
            best = (n, s)
    if best is not None:
        return best[1]
    return repr(data)


def _clixml_unescape(text: str) -> str:
    """Decode CLIXML XML entities and PowerShell's _xHHHH_ escapes."""
    text = html.unescape(text)
    return _CLIXML_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def _decode_ps_stderr(data, hint=None) -> str:
    """Decode PowerShell stderr, stripping CLIXML progress noise and ANSI codes.

    PowerShell 5.1/2.0 emit CLIXML progress XML on stderr for -EncodedCommand;
    PowerShell 5.1/7 also serialize errors/warnings as CLIXML <S S="..."> records.
    Progress records are dropped, error/warning text is rendered as readable text.
    """
    text = _decode_win(data, hint)
    if not text:
        return ""
    if "#< CLIXML" in text:
        chunks = []
        for stream, raw in _CLIXML_STREAM_RE.findall(text):
            kind = (stream or "").strip().lower()
            if kind == "progress":
                continue
            value = _strip_ansi(_clixml_unescape(raw))
            if not value:
                continue
            if kind == "warning":
                value = "WARNING: " + value
            elif kind == "verbose":
                value = "VERBOSE: " + value
            elif kind == "debug":
                value = "DEBUG: " + value
            chunks.append(value)
        if not chunks:
            return ""
        out = "".join(chunks)
        if not out.endswith(("\n", "\r")):
            out += "\n"
        return out
    return _strip_ansi(text)


def _first_shell_executable(candidates: list[str], fallback: str, label: str) -> str:
    looked = []
    for cand in candidates:
        if not cand:
            continue
        looked.append(cand)
        if os.path.isfile(cand):
            return cand
    if _shell_is_windows():
        found = shutil.which(fallback)
        if found:
            return found
        looked.append(f"PATH:{fallback}")
        raise ToolError(f"Shell error: {label} not found; looked at: {', '.join(looked)}")
    return fallback


def _resolve_shell_backend(backend: str) -> tuple[str, str]:
    """Resolve the requested shell backend to (kind, executable) without relying on PATH first."""
    name = (backend or "ps").strip().lower()
    if name == "ps":
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidates = [
            os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
            os.path.join(root, "SysWOW64", "WindowsPowerShell", "v1.0", "powershell.exe"),
        ]
        return "ps", _first_shell_executable(candidates, "powershell", "Windows PowerShell 5.1 (powershell.exe)")
    if name == "ps7":
        pf = os.environ.get("ProgramFiles") or os.environ.get("ProgramW6432") or r"C:\Program Files"
        pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local = os.environ.get("LOCALAPPDATA") or ""
        candidates = [
            os.path.join(pf, "PowerShell", "7", "pwsh.exe"),
            os.path.join(pf, "PowerShell", "7-preview", "pwsh.exe"),
            os.path.join(pf86, "PowerShell", "7", "pwsh.exe"),
            os.path.join(local, "Microsoft", "WindowsApps", "pwsh.exe") if local else "",
        ]
        return "ps", _first_shell_executable(candidates, "pwsh", "PowerShell 7 (pwsh.exe)")
    if name == "cmd":
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidates = [
            os.path.join(root, "System32", "cmd.exe"),
            os.environ.get("COMSPEC") or "",
        ]
        return "cmd", _first_shell_executable(candidates, "cmd", "cmd.exe")
    raise ToolError(f"Shell error: unknown backend {backend!r}; expected one of: {', '.join(_SHELL_BACKENDS)}")


def _default_shell_working_directory() -> str:
    """Return the default working directory: AppData temp (%LOCALAPPDATA%\\Temp), with %TEMP%/%TMP% fallback."""
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Temp"))
    for key in ("TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            candidates.append(value)
    candidates.append(tempfile.gettempdir())
    for raw in candidates:
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
        if os.path.isdir(path):
            return path
        try:
            os.makedirs(path, exist_ok=True)
            if os.path.isdir(path):
                return path
        except OSError:
            continue
    return os.path.abspath(tempfile.gettempdir())


def _resolve_shell_working_directory(cwd: str = "") -> str:
    """Resolve Shell cwd, defaulting to the server user's temp folder."""
    raw = (cwd or "").strip()
    if raw:
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
        if not os.path.isdir(path):
            raise ToolError(f"Shell error: cwd not found or not a directory: {raw}")
        return path
    return _default_shell_working_directory()


def _encode_ps_command(command: str) -> str:
    """Encode a PowerShell command for -EncodedCommand (base64 of UTF-16LE)."""
    return base64.b64encode(command.encode("utf-16-le")).decode("ascii")


def _powershell_major_version(executable: str) -> int:
    """Return the major PowerShell version for executable (cached per process)."""
    cached = _PS_MAJOR_CACHE.get(executable)
    if cached is not None:
        return cached
    if not _shell_is_windows():
        return 5
    major = 0
    try:
        probe = subprocess.run(
            [
                executable,
                *_PS_SHELL_FLAGS,
                "-EncodedCommand",
                _encode_ps_command("$PSVersionTable.PSVersion.Major"),
            ],
            capture_output=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
        out = _decode_win(probe.stdout or b"", _console_output_cp())
        if out.strip():
            major = int(out.strip().splitlines()[-1].strip())
    except Exception:
        major = 0
    if major > 0:
        _PS_MAJOR_CACHE[executable] = major
    return major


def _require_ps_utf8_defaults_support(executable: str) -> None:
    """Raise a clear ToolError when the resolved PowerShell cannot use $PSDefaultParameterValues."""
    major = _powershell_major_version(executable)
    if major >= 3:
        return
    if major == 2:
        raise ToolError(
            "Shell error: utf8_defaults is not supported on PowerShell 2.0 "
            "(requires PowerShell 3.0+ / $PSDefaultParameterValues); "
            "use explicit -Encoding UTF8 or write UTF-8 files with BOM"
        )
    raise ToolError(
        f"Shell error: utf8_defaults requires PowerShell 3.0+; could not determine PowerShell version for {executable}"
    )


def _looks_like_unc(path: str) -> bool:
    return path.startswith("\\\\") or path.startswith("//")


def _build_shell_invocation(
    kind: str,
    executable: str,
    command: str,
    workdir: str,
    utf8_defaults: bool = False,
) -> tuple[list[str] | str, str]:
    """Build (subprocess args, cwd) for the selected backend."""
    if kind == "cmd":
        if _looks_like_unc(workdir):
            # cmd.exe cannot cd /d to a UNC path (it warns and keeps the old cwd);
            # pushd temporarily maps a drive so relative paths work.
            cmdline = f'"{executable}" /d /c pushd "{workdir}" & {command}'
            return cmdline, _default_shell_working_directory()
        return f'"{executable}" /d /c {command}', workdir
    ps_command = (_PS_UTF8_DEFAULTS_PRELUDE if utf8_defaults else "") + command + _PS_EXIT_CODE_POSTLUDE
    return [executable, *_PS_SHELL_FLAGS, "-EncodedCommand", _encode_ps_command(ps_command)], workdir


@dataclass(frozen=True)
class _ShellSpec:
    args: list[str] | str
    cwd: str
    timeout: int
    backend: str  # resolved kind: "ps" or "cmd"


_SHELL_OUTPUT_RAW_CAP = 256 * 1024
_SHELL_OUTPUT_MAX_CHARS = 100_000


def _effective_shell_timeout(timeout: int | None, background: bool) -> int:
    """Command execution timeout: 30s foreground / 90s background when omitted; 0 = unlimited."""
    if timeout is None:
        return 90 if background else 30
    try:
        return int(timeout)
    except (TypeError, ValueError):
        raise ToolError("Shell error: timeout must be an integer number of seconds (0 = no limit)") from None


def _fmt_shell_timeout(timeout: int) -> str:
    return "unlimited" if timeout <= 0 else f"{timeout}s"


def _spawn_shell_process(args: list[str] | str, cwd: str):
    return subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        cwd=cwd,
    )


def _kill_process_tree(proc) -> None:
    pid = getattr(proc, "pid", None)
    if pid and _shell_is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _read_stream(stream, buf: bytearray, cap: int, task, truncated_attr: str) -> None:
    """Drain a pipe into buf (capped), marking truncation without blocking the child."""
    if stream is None:
        return
    exceeded = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if len(buf) < cap:
                room = cap - len(buf)
                if len(chunk) > room:
                    buf.extend(chunk[:room])
                    exceeded = True
                else:
                    buf.extend(chunk)
            else:
                exceeded = True
    except Exception:
        pass
    if exceeded:
        setattr(task, truncated_attr, True)


def _truncate_shell_output(text: str, truncated: bool = False) -> str:
    if truncated or len(text) > _SHELL_OUTPUT_MAX_CHARS:
        return text[:_SHELL_OUTPUT_MAX_CHARS] + "\n[... truncated at 100KB]"
    return text


def _decode_shell_stream(stream_name: str, raw: bytes, backend: str, hint: str | None) -> str:
    if backend == "cmd":
        return _decode_win(raw, hint)
    if stream_name == "stderr":
        return _decode_ps_stderr(raw, hint)
    return _decode_win(raw, hint)


def _shell_task_snapshot(task) -> tuple[str, str]:
    """Return (stdout, stderr) for a Shell task, including partial output while running."""
    if task._done_event.is_set():
        return task.stdout, task.stderr
    hint = task.enc_hint or _console_output_cp()
    stdout = _truncate_shell_output(
        _decode_shell_stream("stdout", bytes(task.raw_stdout), task.backend or "ps", hint),
        task.stdout_truncated,
    ).rstrip("\r\n")
    stderr = _truncate_shell_output(
        _decode_shell_stream("stderr", bytes(task.raw_stderr), task.backend or "ps", hint),
        task.stderr_truncated,
    ).rstrip("\r\n")
    return stdout, stderr


def _shell_result_text(task, stdout: str = "", stderr: str = "", footer: str = "") -> str:
    parts = []
    if stdout:
        parts.append(stdout.rstrip("\r\n"))
    if stderr:
        err = stderr.rstrip("\r\n")
        parts.append(f"[STDERR] {err}")
    if footer:
        parts.append(footer)
    body = "\n".join(parts).strip() or "(no output)"
    return f"[task:{task.task_id}] {body}"


def _shell_error_text(base: str, stdout: str = "", stderr: str = "") -> str:
    """Format a Shell error with partial stdout/stderr (no task id)."""
    parts = []
    if stdout:
        parts.append(stdout.rstrip("\r\n"))
    if stderr:
        err = stderr.rstrip("\r\n")
        parts.append(f"[STDERR] {err}")
    parts.append(base)
    return "\n".join(parts).strip()


def _run_shell_task(task, spec: _ShellSpec) -> None:
    """Worker: acquire SHELL slot, run process, capture output, finalize task."""
    timed_out = False
    try:
        if not task_manager.acquire_slot(task):
            task_manager.finish_task(task, TaskStatus.CANCELLED, error="cancelled before execution")
            return
        if task.is_cancelled:
            task_manager.finish_task(task, TaskStatus.CANCELLED, error="cancelled before execution")
            return
        task.enc_hint = _console_output_cp()
        try:
            proc = _spawn_shell_process(spec.args, spec.cwd)
        except Exception as exc:
            task_manager.finish_task(task, TaskStatus.FAILED, error=f"Shell error: {exc}", stdout="", stderr="")
            return
        task.process = proc
        task.pid = getattr(proc, "pid", None)
        task.stop_callback = lambda: _kill_process_tree(proc)
        task_manager.mark_running(task)
        out_thread = threading.Thread(
            target=_read_stream,
            args=(getattr(proc, "stdout", None), task.raw_stdout, _SHELL_OUTPUT_RAW_CAP, task, "stdout_truncated"),
            daemon=True,
        )
        err_thread = threading.Thread(
            target=_read_stream,
            args=(getattr(proc, "stderr", None), task.raw_stderr, _SHELL_OUTPUT_RAW_CAP, task, "stderr_truncated"),
            daemon=True,
        )
        out_thread.start()
        err_thread.start()
        deadline = (time.time() + spec.timeout) if spec.timeout > 0 else None
        while True:
            if task.is_cancelled:
                _kill_process_tree(proc)
                break
            wait_for = 0.2
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    timed_out = True
                    _kill_process_tree(proc)
                    break
                wait_for = min(wait_for, remaining)
            try:
                proc.wait(timeout=wait_for)
                break
            except subprocess.TimeoutExpired:
                continue
        try:
            proc.wait(timeout=5)
        except Exception:
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        out_thread.join(timeout=3)
        err_thread.join(timeout=3)
        hint = _console_output_cp() or task.enc_hint
        task.enc_hint = hint
        stdout = _truncate_shell_output(
            _decode_shell_stream("stdout", bytes(task.raw_stdout), spec.backend, hint),
            task.stdout_truncated,
        ).rstrip("\r\n")
        stderr = _truncate_shell_output(
            _decode_shell_stream("stderr", bytes(task.raw_stderr), spec.backend, hint),
            task.stderr_truncated,
        ).rstrip("\r\n")
        rc = getattr(proc, "returncode", None)
        if task.is_cancelled:
            task_manager.finish_task(
                task, TaskStatus.CANCELLED, error="stopped", exit_code=rc, stdout=stdout, stderr=stderr
            )
        elif timed_out:
            task_manager.finish_task(
                task,
                TaskStatus.TIMED_OUT,
                error=f"Command timed out after {spec.timeout}s",
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
            )
        elif rc == 0:
            task_manager.finish_task(task, TaskStatus.COMPLETED, exit_code=rc, stdout=stdout, stderr=stderr)
        else:
            task_manager.finish_task(
                task,
                TaskStatus.FAILED,
                error=f"exit code {rc}",
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
            )
    except Exception as exc:
        stdout, stderr = _shell_task_snapshot(task)
        task_manager.finish_task(task, TaskStatus.FAILED, error=f"Shell error: {exc}", stdout=stdout, stderr=stderr)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Shell",
        destructiveHint=True,
        openWorldHint=True,
    )
)
def Shell(
    command: str,
    timeout: int | None = None,
    cwd: str = "",
    backend: str = "ps",
    utf8_defaults: bool = False,
    background: bool = False,
) -> str:
    """Execute a command using the selected Windows shell backend.

    Args:
        command: Command to execute (PowerShell syntax for ps/ps7, cmd.exe syntax for cmd).
        timeout: Command execution timeout in seconds. Default: 30 for foreground calls, 90 for
            background calls. Use 0 for no command timeout. Queue/slot wait is not counted.
        cwd: Working directory to run in. Defaults to AppData temp
            (%LOCALAPPDATA%\\Temp; falls back to %TEMP%/%TMP% if unavailable).
        backend: Shell backend: "ps" (Windows PowerShell 5.1, default), "ps7" (PowerShell 7 / pwsh),
            or "cmd" (cmd.exe).
        utf8_defaults: When True, make PowerShell file cmdlets and redirections default to UTF-8
            (Out-File, Set-Content, Add-Content, Get-Content). Requires PowerShell 3.0+ (PS5.1/PS7);
            PS2.0 and cmd raise an error. Default False keeps native PowerShell defaults.
        background: When True, start the command in the background and return immediately with its
            task id. Use GetTaskStatus(task_id) for status/stdout/stderr and CancelTask(task_id) to
            stop the process tree.

    Notes:
        - ps/ps7 run with -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass and pass the
          command via -EncodedCommand (base64 UTF-16LE); interactive prompts (Read-Host, etc.) fail
          under -NonInteractive.
        - ps7 is located via explicit install paths (not PATH) and requires PowerShell 7 to be installed.
        - cmd runs cmd.exe /d /c and preserves native exit codes; UNC working directories use pushd.
        - For ps/ps7, a non-zero $LASTEXITCODE left by the command (e.g. `cmd /c "exit 5"`) is
          propagated as the process exit code, so the reported [Exit code: N] is the real native code
          rather than PowerShell's generic 1. End the command with the native command (or
          `exit $LASTEXITCODE`) for an exact code; commands ending with `exit N` keep that code.
        - Foreground calls wait up to the MCP tool timeout (env WINREMOTE_MCP_TOOL_TIMEOUT_MS, default
          59s); if it expires, the command keeps running in the background and the response includes
          its task id. Command timeouts (the timeout argument) kill the process tree and raise a
          ToolError that includes any partial stdout/stderr.
    """
    try:
        kind, executable = _resolve_shell_backend(backend)
        if utf8_defaults:
            if kind != "ps":
                raise ToolError("Shell error: utf8_defaults is only supported for PowerShell backends (ps, ps7)")
            _require_ps_utf8_defaults_support(executable)
        workdir = _resolve_shell_working_directory(cwd)
        effective_timeout = _effective_shell_timeout(timeout, background)
        args, run_cwd = _build_shell_invocation(kind, executable, command, workdir, utf8_defaults=utf8_defaults)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"Shell error: {exc}") from exc
    normalized_backend = (backend or "ps").strip().lower()
    task = task_manager.create_task(
        "Shell",
        managed=True,
        command=command,
        backend=normalized_backend,
        background=bool(background),
    )
    spec = _ShellSpec(args=args, cwd=run_cwd, timeout=effective_timeout, backend=kind)
    task_manager.start_worker(task, lambda t: _run_shell_task(t, spec))
    if background:
        return (
            f"[task:{task.task_id}] started in background (backend={normalized_backend}, "
            f"timeout={_fmt_shell_timeout(effective_timeout)}); task id: {task.task_id}; "
            f"use GetTaskStatus('{task.task_id}') or CancelTask('{task.task_id}')"
        )
    timeout_ms = task_manager.mcp_tool_timeout_ms
    wait_seconds = None if timeout_ms <= 0 else timeout_ms / 1000.0
    if not task._done_event.wait(timeout=wait_seconds):
        out, err = _shell_task_snapshot(task)
        secs = f"{wait_seconds:g}"
        parts = [
            f"[task:{task.task_id}] MCP tool timeout expired after {secs}s; task id: {task.task_id}; "
            f"still active (status={task.status.value}, pid={task.pid}); use GetTaskStatus('{task.task_id}') or "
            f"CancelTask('{task.task_id}')"
        ]
        if out:
            parts.append(out.rstrip("\r\n"))
        if err:
            err_line = err.rstrip("\r\n")
            parts.append(f"[STDERR] {err_line}")
        return "\n".join(parts)
    out, err = _shell_task_snapshot(task)
    if task.status == TaskStatus.COMPLETED:
        return _shell_result_text(task, out, err)
    if task.status == TaskStatus.FAILED:
        if task.exit_code is not None:
            return _shell_result_text(task, out, err, f"[Exit code: {task.exit_code}]")
        raise ToolError(_shell_error_text(task.error or "Shell error", out, err))
    if task.status == TaskStatus.TIMED_OUT:
        raise ToolError(_shell_error_text(task.error or f"Command timed out after {effective_timeout}s", out, err))
    if task.status == TaskStatus.CANCELLED:
        return _shell_result_text(task, out, err, "Cancelled during execution")
    raise ToolError(_shell_error_text(task.error or f"Shell task ended with status {task.status.value}", out, err))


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


_BOM_ENCODINGS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


def _detect_bom_encoding(data: bytes) -> str | None:
    """Return a BOM-stripping codec name for UTF-8/UTF-16/UTF-32 BOMs, else None."""
    for bom, codec in _BOM_ENCODINGS:
        if data.startswith(bom):
            return codec
    return None


def _decode_text_bytes(data: bytes, encoding: str) -> str:
    """Decode file bytes, auto-detecting and stripping UTF BOMs for default/'auto' encodings."""
    enc = (encoding or "utf-8").strip()
    lower = enc.lower()
    if lower in ("", "auto", "utf-8", "utf8", "utf-8-sig"):
        codec = _detect_bom_encoding(data)
        if codec is None:
            codec = "utf-8-sig" if lower == "utf-8-sig" else "utf-8"
    else:
        codec = enc
    return data.decode(codec, errors="replace")


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileRead",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileRead(path: str, encoding: str = "utf-8") -> str:
    """Read file content. Returns base64 for binary files.

    Args:
        path: File path.
        encoding: Text encoding (default "utf-8"; "auto" is an alias). With the default/"auto",
            UTF-8, UTF-16 and UTF-32 BOMs are auto-detected and stripped. Explicit encodings
            (e.g. "cp1251", "utf-16-le") are used as-is. Use "binary" for base64 output.
    """
    try:
        p = Path(path)
        if not p.exists():
            raise ToolError(f"File not found: {path}")
        if encoding == "binary":
            data = p.read_bytes()
            return base64.b64encode(data).decode()
        else:
            text = _decode_text_bytes(p.read_bytes(), encoding)
            if len(text) > 100000:
                text = text[:100000] + "\n\n[... truncated at 100KB]"
            return text
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"FileRead error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileWrite",
        destructiveHint=True,
        openWorldHint=False,
    )
)
def FileWrite(path: str, content: str, encoding: str = "utf-8", append: bool | str = False) -> str:
    """Write content to a file.

    Args:
        path: File path.
        content: Content to write.
        encoding: Text encoding (default utf-8).
        append: Append instead of overwrite.
    """
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if _tobool(append) else "w"
        with open(p, mode, encoding=encoding) as f:
            f.write(content)
        return f"Written {len(content)} chars to {path}"
    except Exception as e:
        raise ToolError(f"FileWrite error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileList",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileList(path: str = ".", show_hidden: bool | str = False) -> str:
    """List directory contents with size and modification date.

    Args:
        path: Directory path.
        show_hidden: Include hidden files/folders.
    """
    try:
        from tabulate import tabulate

        p = Path(path)
        if not p.is_dir():
            return f"Not a directory: {path}"

        rows = []
        for item in sorted(p.iterdir()):
            name = item.name
            if not _tobool(show_hidden) and name.startswith("."):
                continue
            try:
                stat = item.stat()
                size = stat.st_size
                mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                kind = "DIR" if item.is_dir() else "FILE"
                if item.is_dir():
                    size_str = "<DIR>"
                elif size < 1024:
                    size_str = f"{size}B"
                elif size < 1048576:
                    size_str = f"{size // 1024}KB"
                else:
                    size_str = f"{size // 1048576}MB"
                rows.append([kind, name, size_str, mtime])
            except Exception:
                rows.append(["?", name, "?", "?"])

        if not rows:
            return "Directory is empty."
        return tabulate(rows, headers=["Type", "Name", "Size", "Modified"], tablefmt="simple")
    except Exception as e:
        raise ToolError(f"FileList error: {e}") from e


@mcp.tool(
    annotations=ToolAnnotations(
        title="FileSearch",
        readOnlyHint=True,
        openWorldHint=False,
    )
)
def FileSearch(pattern: str, path: str = ".", recursive: bool | str = True, limit: int = 50) -> str:
    """Search files by name pattern.

    Args:
        pattern: Glob pattern (e.g. '*.py', 'report*').
        path: Root directory to search.
        recursive: Search subdirectories.
        limit: Max results.
    """
    try:
        p = Path(path)
        if _tobool(recursive):
            matches = list(p.rglob(pattern))
        else:
            matches = list(p.glob(pattern))

        if not matches:
            return f"No files matching '{pattern}' in {path}"

        lines = []
        for m in matches[:limit]:
            try:
                size = m.stat().st_size
                lines.append(f"  {m} ({size} bytes)")
            except Exception:
                lines.append(f"  {m}")

        result = f"Found {len(matches)} files"
        if len(matches) > limit:
            result += f" (showing first {limit})"
        result += ":\n" + "\n".join(lines)
        return result
    except Exception as e:
        raise ToolError(f"FileSearch error: {e}") from e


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
    try:
        p = Path(path)
        if not p.exists():
            raise ToolError(f"File not found: {path}")
        data = p.read_bytes()
        b64 = base64.b64encode(data).decode()
        return f"base64:{len(data)}bytes:{b64}"
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"FileDownload error: {e}") from e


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
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = base64.b64decode(data_base64, validate=True)
        p.write_bytes(data)
        return f"Written {len(data)} bytes to {path}"
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"FileUpload error: {e}") from e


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
        task_id: The task ID returned when the tool was invoked (raw id, "task:<id>" or "[task:<id>] ...").
    """
    result = task_manager.cancel_task(task_id)
    if "error" in result:
        raise ToolError(f"Cancel failed: {result['error']}")
    if result.get("managed"):
        tid = result["task_id"]
        tool_name = result["tool_name"]
        if result["status"] == "cancelled":
            if result.get("was_running"):
                return f"Stopped task {tid} ({tool_name}) — process tree killed"
            return f"Cancelled pending task {tid} ({tool_name})"
        if result["status"] == "cancelling":
            return f"Stopping task {tid} ({tool_name}) — kill signal sent; check GetTaskStatus('{tid}')"
        return f"Cancelled task {tid} ({tool_name})"
    return f"Cancelled task {task_id} ({result['tool_name']})"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def GetTaskStatus(task_id: str = "") -> str:
    """Get status of a specific task or list recent tasks.

    Args:
        task_id: If provided, get status of this task (raw id, "task:<id>" or "[task:<id>] ...").
            JSON includes status, human-readable duration ("1.49s"/"12ms") + duration_ms,
            and output fields: Shell tasks have exit_code/stdout/stderr (plus command/backend/pid);
            other tools have output/images/output_truncated.
            If empty, list recent tasks.
    """
    import json

    if task_id:
        tid = normalize_task_id(task_id)
        task = task_manager.get_task_model(tid)
        if task is None:
            raise ToolError(f"Task {tid} not found")
        info = task.to_dict()
        if task.managed:
            stdout, stderr = _shell_task_snapshot(task)
            info["stdout"] = stdout
            info["stderr"] = stderr
        return json.dumps(info, indent=2, ensure_ascii=False)
    tasks = task_manager.list_tasks()
    if not tasks:
        return "No tasks in history."
    lines = ["Recent tasks:"]
    for t in tasks[:20]:
        dur = f" ({t['duration']})" if t.get("duration") is not None else ""
        err = f" — {t['error']}" if t.get("error") else ""
        cmd = f" — {t['command'][:100]!r}" if t.get("command") else ""
        lines.append(f"  [{t['task_id']}] {t['tool_name']} → {t['status']}{dur}{err}{cmd}")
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
        dur = f" ({t['duration']})" if t.get("duration") is not None else ""
        extra = ""
        if t.get("pid") is not None:
            extra += f" pid={t['pid']}"
        if t.get("command"):
            extra += f" cmd={t['command'][:100]!r}"
        lines.append(f"  [{t['task_id']}] {t['tool_name']} [{t['category']}] {t['status']}{dur}{extra}")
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
    # Shell manages its own task (background / tool timeout / stop process tree).
    skip = {"CancelTask", "GetTaskStatus", "GetRunningTasks", "Shell"}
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
