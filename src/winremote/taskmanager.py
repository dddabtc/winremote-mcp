"""Task manager with concurrency control, error resilience, and cancellation."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from fastmcp.exceptions import ToolError

logger = logging.getLogger("winremote.taskmanager")

_TASK_OUTPUT_MAX_CHARS = 100_000


def _format_duration(seconds: float | None) -> str | None:
    """Human-readable duration with units (ms under 1s, seconds above)."""
    if seconds is None:
        return None
    ms = max(0, int(round(seconds * 1000)))
    if ms < 1000:
        return f"{ms}ms"
    return f"{seconds:.2f}s"


def _serialize_task_result(result: Any) -> tuple[str, int, bool]:
    """Turn a non-Shell tool result into (text output, image count, truncated)."""
    images = 0
    parts: list[str] = []
    if result is None:
        text = ""
    elif isinstance(result, str):
        text = result
    elif isinstance(result, (list, tuple)):
        for item in result:
            item_text = getattr(item, "text", None)
            if isinstance(item_text, str):
                parts.append(item_text)
            elif hasattr(item, "data"):
                images += 1
                mime = getattr(item, "mime_type", None) or getattr(item, "mimeType", None) or "image"
                parts.append(f"[image: {mime}]")
            else:
                parts.append(str(item))
        text = "\n".join(parts)
    elif isinstance(result, dict):
        try:
            text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        except Exception:
            text = str(result)
    else:
        text = str(result)
    truncated = len(text) > _TASK_OUTPUT_MAX_CHARS
    if truncated:
        text = text[:_TASK_OUTPUT_MAX_CHARS] + "\n[... truncated at 100KB]"
    return text, images, truncated


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class ToolCategory(str, Enum):
    """Tool concurrency categories."""

    # Desktop interaction — mouse/keyboard/screen capture. Must be exclusive.
    DESKTOP = "desktop"
    # File system operations — can run concurrently with each other.
    FILE = "file"
    # System queries — read-only, fully concurrent.
    QUERY = "query"
    # Shell commands — semi-concurrent (limited pool).
    SHELL = "shell"
    # Network tools — fully concurrent.
    NETWORK = "network"


# Which tools belong to which category
TOOL_CATEGORIES: dict[str, ToolCategory] = {
    # Desktop — exclusive lock
    "Snapshot": ToolCategory.DESKTOP,
    "AnnotatedSnapshot": ToolCategory.DESKTOP,
    "Click": ToolCategory.DESKTOP,
    "Type": ToolCategory.DESKTOP,
    "Scroll": ToolCategory.DESKTOP,
    "Move": ToolCategory.DESKTOP,
    "Shortcut": ToolCategory.DESKTOP,
    "FocusWindow": ToolCategory.DESKTOP,
    "MinimizeAll": ToolCategory.DESKTOP,
    "App": ToolCategory.DESKTOP,
    "OCR": ToolCategory.DESKTOP,
    "ScreenRecord": ToolCategory.DESKTOP,
    "LockScreen": ToolCategory.DESKTOP,
    "Wait": ToolCategory.DESKTOP,
    # File operations
    "FileRead": ToolCategory.FILE,
    "FileWrite": ToolCategory.FILE,
    "FileList": ToolCategory.FILE,
    "FileSearch": ToolCategory.FILE,
    "FileDownload": ToolCategory.FILE,
    "FileUpload": ToolCategory.FILE,
    # System queries — concurrent
    "GetSystemInfo": ToolCategory.QUERY,
    "GetClipboard": ToolCategory.QUERY,
    "SetClipboard": ToolCategory.QUERY,
    "ListProcesses": ToolCategory.QUERY,
    "KillProcess": ToolCategory.QUERY,
    "Notification": ToolCategory.QUERY,
    "RegRead": ToolCategory.QUERY,
    "RegWrite": ToolCategory.QUERY,
    "ServiceList": ToolCategory.QUERY,
    "ServiceStart": ToolCategory.QUERY,
    "ServiceStop": ToolCategory.QUERY,
    "TaskList": ToolCategory.QUERY,
    "TaskCreate": ToolCategory.QUERY,
    "TaskDelete": ToolCategory.QUERY,
    "EventLog": ToolCategory.QUERY,
    # Shell
    "Shell": ToolCategory.SHELL,
    "Scrape": ToolCategory.SHELL,
    # Network
    "Ping": ToolCategory.NETWORK,
    "PortCheck": ToolCategory.NETWORK,
    "NetConnections": ToolCategory.NETWORK,
}

# Default max concurrent tasks per category
_DEFAULT_CATEGORY_LIMITS: dict[ToolCategory, int] = {
    ToolCategory.DESKTOP: 1,  # Exclusive — only one at a time
    ToolCategory.FILE: 5,
    ToolCategory.QUERY: 10,
    ToolCategory.SHELL: 10,
    ToolCategory.NETWORK: 5,
}

DEFAULT_MCP_TOOL_TIMEOUT_MS = 59000


def _load_mcp_tool_timeout_ms(environ: Mapping[str, str] | None = None) -> int:
    """Load the foreground Shell MCP tool budget in ms (0 disables the deadline)."""
    env = os.environ if environ is None else environ
    raw = env.get("WINREMOTE_MCP_TOOL_TIMEOUT_MS")
    if raw is None or not raw.strip():
        return DEFAULT_MCP_TOOL_TIMEOUT_MS
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"WINREMOTE_MCP_TOOL_TIMEOUT_MS must be a non-negative integer (milliseconds), got {raw!r}"
        ) from None
    if value < 0:
        raise ValueError(f"WINREMOTE_MCP_TOOL_TIMEOUT_MS must be a non-negative integer (milliseconds), got {raw!r}")
    return value


def _load_category_limits(environ: Mapping[str, str] | None = None) -> dict[ToolCategory, int]:
    """Load per-category limits from CATEGORY_LIMITS_<CATEGORY> environment variables.

    Unset/empty variables fall back to the built-in defaults. Values must be
    positive integers; invalid values raise ValueError at startup.
    """
    env = os.environ if environ is None else environ
    limits: dict[ToolCategory, int] = {}
    for category, default in _DEFAULT_CATEGORY_LIMITS.items():
        key = f"CATEGORY_LIMITS_{category.name}"
        raw = env.get(key)
        if raw is None or not raw.strip():
            limits[category] = default
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            raise ValueError(f"{key} must be a positive integer, got {raw!r}") from None
        if value < 1:
            raise ValueError(f"{key} must be a positive integer, got {raw!r}")
        limits[category] = value
    return limits


# Max concurrent tasks per category (defaults can be overridden via environment).
CATEGORY_LIMITS: dict[ToolCategory, int] = _load_category_limits()
# Foreground Shell MCP tool timeout budget (milliseconds; 0 = no deadline).
MCP_TOOL_TIMEOUT_MS: int = _load_mcp_tool_timeout_ms()

_TASK_ID_RE = re.compile(r"^(?:\[task:|task:)([^\s\]]+)\]?")


def normalize_task_id(task_id: str | None) -> str:
    """Accept a raw task id, ``task:<id>`` or ``[task:<id>] ...`` and return the raw id."""
    text = (task_id or "").strip()
    match = _TASK_ID_RE.match(text)
    return match.group(1) if match else text


@dataclass
class TaskInfo:
    """Tracks a running task."""

    task_id: str
    tool_name: str
    category: ToolCategory
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    result: Any = None
    error: str | None = None
    _cancel_event: threading.Event = field(default_factory=threading.Event)
    # Managed task (Shell) fields
    managed: bool = False
    command: str | None = None
    backend: str | None = None
    background: bool = False
    pid: int | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    images: int = 0
    output_truncated: bool = False
    enc_hint: str | None = None
    raw_stdout: bytearray = field(default_factory=bytearray, repr=False)
    raw_stderr: bytearray = field(default_factory=bytearray, repr=False)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    process: Any = field(default=None, repr=False)
    stop_callback: Callable[[], None] | None = field(default=None, repr=False)
    _done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _slot_held: bool = field(default=False, repr=False)

    @property
    def duration(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.completed_at or time.time()
        return round(end - self.started_at, 2)

    @property
    def duration_seconds(self) -> float | None:
        """Raw duration in seconds (for ms-precision formatting)."""
        if self.started_at is None:
            return None
        end = self.completed_at or time.time()
        return max(0.0, end - self.started_at)

    def cancel(self) -> bool:
        """Request cancellation."""
        if self.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            self._cancel_event.set()
            self.status = TaskStatus.CANCELLED
            self.completed_at = time.time()
            return True
        return False

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def to_dict(self) -> dict:
        elapsed = self.duration_seconds
        data = {
            "task_id": self.task_id,
            "tool_name": self.tool_name,
            "category": self.category.value,
            "status": self.status.value,
            "duration": _format_duration(elapsed),
            "duration_ms": int(round(elapsed * 1000)) if elapsed is not None else None,
            "error": self.error,
        }
        if self.managed:
            data.update(
                {
                    "command": self.command,
                    "backend": self.backend,
                    "background": self.background,
                    "pid": self.pid,
                    "exit_code": self.exit_code,
                    "stdout": self.stdout,
                    "stderr": self.stderr,
                }
            )
        else:
            data.update(
                {
                    "output": self.output,
                    "images": self.images,
                    "output_truncated": self.output_truncated,
                }
            )
        return data


class TaskManager:
    """Manages task execution with concurrency control and cancellation."""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskInfo] = {}
        # Semaphores per category for concurrency control
        self._semaphores: dict[ToolCategory, asyncio.Semaphore] = {}
        # Thread-based semaphores for sync tools
        self._thread_semaphores: dict[ToolCategory, threading.Semaphore] = {
            cat: threading.Semaphore(limit) for cat, limit in CATEGORY_LIMITS.items()
        }
        self._lock = threading.Lock()
        # Keep max N completed tasks in history
        self._max_history = 100

    def _get_semaphore(self, category: ToolCategory) -> asyncio.Semaphore:
        """Get or create async semaphore for a category."""
        if category not in self._semaphores:
            limit = CATEGORY_LIMITS.get(category, 5)
            self._semaphores[category] = asyncio.Semaphore(limit)
        return self._semaphores[category]

    @property
    def mcp_tool_timeout_ms(self) -> int:
        """Foreground Shell MCP tool timeout in milliseconds (0 = disabled)."""
        return MCP_TOOL_TIMEOUT_MS

    def create_task(
        self,
        tool_name: str,
        *,
        managed: bool = False,
        command: str | None = None,
        backend: str | None = None,
        background: bool = False,
    ) -> TaskInfo:
        """Register a new task."""
        category = TOOL_CATEGORIES.get(tool_name, ToolCategory.QUERY)
        task = TaskInfo(
            task_id=uuid.uuid4().hex[:12],
            tool_name=tool_name,
            category=category,
            managed=managed,
            command=command,
            backend=backend,
            background=background,
        )
        with self._lock:
            self._tasks[task.task_id] = task
            self._cleanup_old()
        return task

    def cancel_task(self, task_id: str) -> dict:
        """Cancel a task by ID."""
        task_id = normalize_task_id(task_id)
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": f"Task {task_id} not found"}
            if task.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
                return {"error": f"Task {task_id} is already {task.status.value}"}
            if not task.managed:
                if task.cancel():
                    return {"status": "cancelled", "task_id": task_id, "tool_name": task.tool_name}
                return {"error": f"Task {task_id} is already {task.status.value}"}
            was_running = task.status == TaskStatus.RUNNING
            task._cancel_event.set()
            stop_callback = task.stop_callback if was_running else None
        if stop_callback is not None:
            try:
                stop_callback()
            except Exception:
                logger.exception("stop callback failed for task %s", task_id)
        done = task._done_event.wait(timeout=5.0)
        if done:
            return {
                "status": task.status.value,
                "task_id": task_id,
                "tool_name": task.tool_name,
                "managed": True,
                "was_running": was_running,
            }
        return {
            "status": "cancelling",
            "task_id": task_id,
            "tool_name": task.tool_name,
            "managed": True,
            "was_running": was_running,
        }

    def get_task_model(self, task_id: str) -> TaskInfo | None:
        """Get the TaskInfo object by ID (for managed tasks with live output)."""
        task_id = normalize_task_id(task_id)
        with self._lock:
            return self._tasks.get(task_id)

    def mark_running(self, task: TaskInfo) -> None:
        """Mark a managed task as running."""
        with self._lock:
            task.status = TaskStatus.RUNNING
            task.started_at = time.time()

    def finish_task(
        self,
        task: TaskInfo,
        status: TaskStatus,
        *,
        error: str | None = None,
        exit_code: int | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
    ) -> None:
        """Finalize a managed task exactly once."""
        with self._lock:
            if task._done_event.is_set():
                return
            task.status = status
            if error is not None:
                task.error = error
            if exit_code is not None:
                task.exit_code = exit_code
            if stdout is not None:
                task.stdout = stdout
            if stderr is not None:
                task.stderr = stderr
            task.completed_at = time.time()
            task._done_event.set()
            self._cleanup_old()

    def acquire_slot(self, task: TaskInfo, poll_interval: float = 0.1) -> bool:
        """Wait for a category slot for a managed task; False if cancelled while waiting."""
        sem = self._thread_semaphores.get(task.category)
        if sem is None:
            return True
        while not task.is_cancelled:
            if sem.acquire(timeout=poll_interval):
                with self._lock:
                    task._slot_held = True
                return True
        return False

    def release_slot(self, task: TaskInfo) -> None:
        """Release a managed task's category slot (idempotent)."""
        sem = self._thread_semaphores.get(task.category)
        if sem is None:
            return
        with self._lock:
            if not task._slot_held:
                return
            task._slot_held = False
        try:
            sem.release()
        except ValueError:
            pass

    def start_worker(self, task: TaskInfo, target: Callable[[TaskInfo], None]) -> threading.Thread:
        """Run a managed task target in a daemon thread, finalizing on unexpected errors."""

        def _runner() -> None:
            try:
                target(task)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("Managed task %s failed unexpectedly", task.task_id)
                if not task._done_event.is_set():
                    self.finish_task(task, TaskStatus.FAILED, error=f"Shell error: {exc}")
            finally:
                self.release_slot(task)
                if not task._done_event.is_set():
                    self.finish_task(task, TaskStatus.FAILED, error="Shell error: task ended unexpectedly")

        thread = threading.Thread(
            target=_runner,
            name=f"winremote-{task.tool_name}-{task.task_id}",
            daemon=True,
        )
        thread.start()
        return thread

    def list_tasks(self, status: str | None = None) -> list[dict]:
        """List tasks, optionally filtered by status."""
        with self._lock:
            tasks = list(self._tasks.values())
        if status:
            tasks = [t for t in tasks if t.status.value == status]
        # Most recent first
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return [t.to_dict() for t in tasks[:50]]

    def get_task(self, task_id: str) -> dict | None:
        """Get task info by ID."""
        task_id = normalize_task_id(task_id)
        with self._lock:
            task = self._tasks.get(task_id)
        return task.to_dict() if task else None

    def _cleanup_old(self) -> None:
        """Remove old completed tasks beyond max_history."""
        completed = [
            t
            for t in self._tasks.values()
            if t.status
            in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.TIMED_OUT,
                TaskStatus.CANCELLED,
            )
        ]
        if len(completed) > self._max_history:
            completed.sort(key=lambda t: t.created_at)
            for t in completed[: len(completed) - self._max_history]:
                self._tasks.pop(t.task_id, None)

    def wrap_sync_tool(self, tool_name: str, func: Callable) -> Callable:
        """Wrap a synchronous tool function with error handling + concurrency control."""
        category = TOOL_CATEGORIES.get(tool_name, ToolCategory.QUERY)
        sem = self._thread_semaphores.get(category)

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            task = self.create_task(tool_name)

            # Try to acquire semaphore
            if sem and not sem.acquire(timeout=30):
                task.status = TaskStatus.FAILED
                task.error = f"Timeout waiting for {category.value} lock (another {category.value} task is running)"
                task.completed_at = time.time()
                raise ToolError(f"[task:{task.task_id}] {task.error}")

            try:
                if task.is_cancelled:
                    return f"[task:{task.task_id}] Cancelled before execution"

                task.status = TaskStatus.RUNNING
                task.started_at = time.time()

                result = func(*args, **kwargs)

                if task.is_cancelled:
                    return f"[task:{task.task_id}] Cancelled during execution"

                if not task.managed:
                    task.output, task.images, task.output_truncated = _serialize_task_result(result)
                task.status = TaskStatus.COMPLETED
                task.completed_at = time.time()

                # Prepend task_id to text results
                if isinstance(result, str):
                    return f"[task:{task.task_id}] {result}"
                if isinstance(result, list):
                    # For multi-content results (images + text), prepend task_id to first text
                    injected = False
                    for item in result:
                        if hasattr(item, "text") and not injected:
                            item.text = f"[task:{task.task_id}] {item.text}"
                            injected = True
                    if not injected:
                        # Add task_id as first element
                        from mcp.types import TextContent

                        result.insert(0, TextContent(type="text", text=f"[task:{task.task_id}]"))
                    return result
                return result

            except Exception as e:
                task.status = TaskStatus.FAILED
                task.error = str(e)
                task.completed_at = time.time()
                logger.error("Tool %s failed: %s\n%s", tool_name, e, traceback.format_exc())
                if isinstance(e, ToolError):
                    raise
                raise ToolError(f"[task:{task.task_id}] Error in {tool_name}: {e}") from e

            finally:
                if sem:
                    sem.release()

        return wrapper


# Global task manager instance
manager = TaskManager()
