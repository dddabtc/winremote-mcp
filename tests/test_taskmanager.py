"""Unit tests for TaskManager concurrency/cancellation logic."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from winremote.taskmanager import (
    _DEFAULT_CATEGORY_LIMITS,
    TaskManager,
    TaskStatus,
    ToolCategory,
    _load_category_limits,
    _load_mcp_tool_timeout_ms,
)


class TestTaskManager:
    def setup_method(self):
        self.tm = TaskManager()

    def test_create_task(self):
        task = self.tm.create_task("Click")
        assert task.tool_name == "Click"
        assert task.category == ToolCategory.DESKTOP
        assert task.status == TaskStatus.PENDING

    def test_cancel_task(self):
        task = self.tm.create_task("Shell")
        result = self.tm.cancel_task(task.task_id)
        assert result["status"] == "cancelled"
        assert task.status == TaskStatus.CANCELLED

    def test_cancel_nonexistent(self):
        result = self.tm.cancel_task("doesnotexist")
        assert "error" in result

    def test_cancel_completed_task(self):
        task = self.tm.create_task("Ping")
        task.status = TaskStatus.COMPLETED
        result = self.tm.cancel_task(task.task_id)
        assert "error" in result

    def test_list_tasks(self):
        self.tm.create_task("Click")
        self.tm.create_task("Shell")
        tasks = self.tm.list_tasks()
        assert len(tasks) == 2

    def test_list_tasks_filter(self):
        t1 = self.tm.create_task("Click")
        t1.status = TaskStatus.RUNNING
        t2 = self.tm.create_task("Shell")
        t2.status = TaskStatus.COMPLETED
        running = self.tm.list_tasks("running")
        assert len(running) == 1
        assert running[0]["tool_name"] == "Click"

    def test_get_task(self):
        task = self.tm.create_task("Snapshot")
        info = self.tm.get_task(task.task_id)
        assert info is not None
        assert info["tool_name"] == "Snapshot"

    def test_get_task_not_found(self):
        assert self.tm.get_task("nope") is None

    def test_wrap_sync_tool(self):
        def my_tool(x):
            return f"result={x}"

        wrapped = self.tm.wrap_sync_tool("Click", my_tool)
        result = wrapped(42)
        assert "result=42" in result
        assert "task:" in result

    def test_wrap_sync_tool_error(self):
        def bad_tool():
            raise RuntimeError("boom")

        wrapped = self.tm.wrap_sync_tool("Shell", bad_tool)
        with pytest.raises(ToolError, match="boom"):
            wrapped()

    def test_task_duration(self):
        import time

        task = self.tm.create_task("Wait")
        task.started_at = time.time() - 2.0
        task.completed_at = time.time()
        assert task.duration is not None
        assert task.duration >= 1.5

    def test_tool_categories(self):
        from winremote.taskmanager import TOOL_CATEGORIES

        assert TOOL_CATEGORIES["Click"] == ToolCategory.DESKTOP
        assert TOOL_CATEGORIES["Shell"] == ToolCategory.SHELL
        assert TOOL_CATEGORIES["Ping"] == ToolCategory.NETWORK
        assert TOOL_CATEGORIES["FileRead"] == ToolCategory.FILE


class TestCategoryLimitsEnv:
    def test_defaults_without_env(self):
        limits = _load_category_limits({})
        assert limits == _DEFAULT_CATEGORY_LIMITS
        assert limits[ToolCategory.DESKTOP] == 1
        assert limits[ToolCategory.FILE] == 5
        assert limits[ToolCategory.QUERY] == 10
        assert limits[ToolCategory.SHELL] == 10
        assert limits[ToolCategory.NETWORK] == 5

    def test_shell_override(self):
        limits = _load_category_limits({"CATEGORY_LIMITS_SHELL": "7"})
        assert limits[ToolCategory.SHELL] == 7
        assert limits[ToolCategory.DESKTOP] == 1
        assert limits[ToolCategory.FILE] == 5

    def test_all_categories_override(self):
        env = {
            "CATEGORY_LIMITS_DESKTOP": "2",
            "CATEGORY_LIMITS_FILE": "6",
            "CATEGORY_LIMITS_QUERY": "11",
            "CATEGORY_LIMITS_SHELL": "4",
            "CATEGORY_LIMITS_NETWORK": "8",
        }
        limits = _load_category_limits(env)
        assert limits == {
            ToolCategory.DESKTOP: 2,
            ToolCategory.FILE: 6,
            ToolCategory.QUERY: 11,
            ToolCategory.SHELL: 4,
            ToolCategory.NETWORK: 8,
        }

    def test_empty_value_falls_back_to_default(self):
        limits = _load_category_limits({"CATEGORY_LIMITS_SHELL": "   "})
        assert limits[ToolCategory.SHELL] == 10

    @pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5"])
    def test_invalid_value_raises(self, raw):
        with pytest.raises(ValueError, match=r"CATEGORY_LIMITS_SHELL must be a positive integer"):
            _load_category_limits({"CATEGORY_LIMITS_SHELL": raw})


class TestMcpToolTimeoutEnv:
    def test_default(self):
        assert _load_mcp_tool_timeout_ms({}) == 59000
        assert _load_mcp_tool_timeout_ms({"WINREMOTE_MCP_TOOL_TIMEOUT_MS": "  "}) == 59000

    def test_override(self):
        assert _load_mcp_tool_timeout_ms({"WINREMOTE_MCP_TOOL_TIMEOUT_MS": "3000"}) == 3000
        assert _load_mcp_tool_timeout_ms({"WINREMOTE_MCP_TOOL_TIMEOUT_MS": "0"}) == 0

    @pytest.mark.parametrize("raw", ["abc", "-1", "1.5"])
    def test_invalid(self, raw):
        with pytest.raises(ValueError, match="WINREMOTE_MCP_TOOL_TIMEOUT_MS must be a non-negative integer"):
            _load_mcp_tool_timeout_ms({"WINREMOTE_MCP_TOOL_TIMEOUT_MS": raw})


class TestManagedTaskPrimitives:
    def test_create_managed_task_defaults(self):
        tm = TaskManager()
        task = tm.create_task("Shell", managed=True, command="echo hi", backend="ps", background=True)
        assert task.managed is True
        assert task.background is True
        assert task.command == "echo hi"
        assert task.backend == "ps"
        info = tm.get_task(task.task_id)
        assert info["status"] == "pending"
        assert info["command"] == "echo hi"
        assert info["stdout"] == ""

    def test_finish_task_once(self):
        tm = TaskManager()
        task = tm.create_task("Shell", managed=True, command="x", backend="ps")
        tm.finish_task(task, TaskStatus.COMPLETED, exit_code=0, stdout="ok", stderr="")
        tm.finish_task(task, TaskStatus.FAILED, error="late")
        assert task.status == TaskStatus.COMPLETED
        assert task.stdout == "ok"
        assert task._done_event.is_set()

    def test_cancel_pending_managed_task(self):
        import time

        tm = TaskManager()
        task = tm.create_task("Shell", managed=True, command="x", backend="ps")

        def worker(t):
            while not t.is_cancelled:
                time.sleep(0.01)
            tm.finish_task(t, TaskStatus.CANCELLED, error="cancelled before execution")

        tm.start_worker(task, worker)
        result = tm.cancel_task(f"[task:{task.task_id}]")
        assert result["status"] == "cancelled"
        assert result["managed"] is True
        assert task.is_cancelled

    def test_normalize_task_id(self):
        from winremote.taskmanager import normalize_task_id

        assert normalize_task_id("[task:abc123] hello") == "abc123"
        assert normalize_task_id("task:abc123") == "abc123"
        assert normalize_task_id("abc123") == "abc123"


class TestTaskOutputAndDurationFormat:
    def test_to_dict_duration_units_and_ms(self):
        tm = TaskManager()
        task = tm.create_task("Wait")
        info = task.to_dict()
        assert info["duration"] is None
        assert info["duration_ms"] is None
        task.started_at = 100.0
        task.completed_at = 101.49
        info = task.to_dict()
        assert info["duration"] == "1.49s"
        assert info["duration_ms"] == 1490
        task.completed_at = 100.004
        info = task.to_dict()
        assert info["duration"] == "4ms"
        assert info["duration_ms"] == 4
        task.completed_at = 165.24
        info = task.to_dict()
        assert info["duration"] == "65.24s"
        assert info["duration_ms"] == 65240

    def test_non_managed_string_result_output(self):
        tm = TaskManager()

        def my_tool():
            return "alpha\nbeta"

        wrapped = tm.wrap_sync_tool("ListProcesses", my_tool)
        result = wrapped()
        assert "task:" in result
        task = tm.get_task_model(result.split("]")[0].replace("[task:", ""))
        assert task is not None
        info = task.to_dict()
        assert info["tool_name"] == "ListProcesses"
        assert info["status"] == "completed"
        assert info["output"] == "alpha\nbeta"
        assert info["images"] == 0
        assert info["output_truncated"] is False
        assert info["duration"] is not None and (info["duration"].endswith("ms") or info["duration"].endswith("s"))

    def test_non_managed_image_text_result_output(self):
        tm = TaskManager()

        class FakeImage:
            data = "base64data"
            mimeType = "image/jpeg"

        class FakeText:
            text = "**Screenshot:** summary"

        def snap():
            return [FakeImage(), FakeText()]

        wrapped = tm.wrap_sync_tool("Snapshot", snap)
        result = wrapped()
        assert isinstance(result, list)
        tasks = [t for t in tm.list_tasks() if t["tool_name"] == "Snapshot"]
        info = tasks[0]
        assert info["output"] == "[image: image/jpeg]\n**Screenshot:** summary"
        assert info["images"] == 1
        assert info["output_truncated"] is False
        assert "base64data" not in info["output"]

    def test_non_managed_output_truncated_at_100kb(self):
        tm = TaskManager()

        def huge():
            return "x" * 100_005

        wrapped = tm.wrap_sync_tool("FileRead", huge)
        wrapped()
        info = tm.list_tasks()[0]
        assert info["output_truncated"] is True
        assert info["output"].endswith("\n[... truncated at 100KB]")
        assert len(info["output"]) == 100_000 + len("\n[... truncated at 100KB]")

    def test_get_task_status_json_for_snapshot_has_output_and_units(self):
        import json
        import time

        from winremote import __main__
        from winremote.taskmanager import TaskStatus
        from winremote.taskmanager import manager as global_manager

        task = global_manager.create_task("Snapshot")
        task.status = TaskStatus.COMPLETED
        task.started_at = time.time() - 0.15
        task.completed_at = task.started_at + 0.15
        task.output = "**Screenshot:** summary"
        task.images = 1
        info = json.loads(__main__.GetTaskStatus(task.task_id))
        assert info["tool_name"] == "Snapshot"
        assert info["status"] == "completed"
        assert info["duration"] == "150ms"
        assert info["duration_ms"] == 150
        assert info["output"] == "**Screenshot:** summary"
        assert info["images"] == 1
        assert info["output_truncated"] is False
