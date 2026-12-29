"""Unit tests for Shell (task-managed), Scrape and App tools."""

from __future__ import annotations

import base64
import io
import json
import re
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

_TASK_PREFIX = re.compile(r"^\[task:([0-9a-f]+)\]\s*")


class FakeProc:
    """Minimal Popen stand-in for Shell task runner tests."""

    _next_pid = 1000

    def __init__(
        self,
        stdout: bytes = b"",
        stderr: bytes = b"",
        returncode: int = 0,
        wait_raises: int = 0,
        wait_delay: float = 0.0,
    ) -> None:
        self.stdout = io.BytesIO(stdout) if stdout is not None else None
        self.stderr = io.BytesIO(stderr) if stderr is not None else None
        self.pid = FakeProc._next_pid
        FakeProc._next_pid += 1
        self._rc = returncode
        self.returncode: int | None = None
        self._wait_raises = wait_raises
        self._wait_delay = wait_delay
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        if self._wait_delay:
            time.sleep(self._wait_delay if timeout is None else min(self._wait_delay, timeout))
        if self._wait_raises > 0:
            self._wait_raises -= 1
            raise subprocess.TimeoutExpired("cmd", timeout if timeout is not None else 1)
        self.returncode = self._rc
        return self._rc

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._wait_raises = 0
        self._wait_delay = 0.0


def _call_tool(tool_name, *args, **kwargs):
    from winremote import __main__

    tools = {
        "App": __main__.App,
        "CancelTask": __main__.CancelTask,
        "GetTaskStatus": __main__.GetTaskStatus,
        "GetRunningTasks": __main__.GetRunningTasks,
        "Scrape": __main__.Scrape,
        "Shell": __main__.Shell,
    }
    return tools[tool_name](*args, **kwargs)


def _task_id(result: str) -> str:
    match = _TASK_PREFIX.match(result)
    assert match, f"no task prefix in {result!r}"
    return match.group(1)


def _body(result: str) -> str:
    return _TASK_PREFIX.sub("", result, count=1)


def _status(task_id: str):
    from winremote import __main__

    return json.loads(__main__.GetTaskStatus(task_id))


def _wait_task(task_id: str, timeout: float = 5.0):
    from winremote.taskmanager import manager as task_manager

    task = task_manager.get_task_model(task_id)
    assert task is not None
    assert task._done_event.wait(timeout), f"task {task_id} did not finish"
    return task


class TestShell:
    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_success(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"hello\r\n")
        result = _call_tool("Shell", command="echo hello")
        tid = _task_id(result)
        assert "hello" in result
        info = _status(tid)
        assert info["status"] == "completed"
        assert info["stdout"] == "hello"
        assert info["stderr"] == ""

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_stderr_nonzero(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"out\r\n", stderr=b"error msg\r\n", returncode=2)
        result = _call_tool("Shell", command="bad")
        tid = _task_id(result)
        assert "out" in result and "[STDERR] error msg" in result and "[Exit code: 2]" in result
        info = _status(tid)
        assert info["status"] == "failed"
        assert info["exit_code"] == 2
        assert info["stdout"] == "out"
        assert info["stderr"] == "error msg"

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_start_error(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.side_effect = OSError("boom")
        with pytest.raises(ToolError, match="Shell error: boom") as exc:
            _call_tool("Shell", command="x")
        assert "[task:" not in str(exc.value)

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_command_timeout_returns_partial_output(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import taskmanager as tm

        monkeypatch.setenv("TEMP", str(tmp_path))
        proc = FakeProc(stdout=b"partial-out\r\n", stderr=b"partial-err\r\n", wait_raises=10**9, wait_delay=0.05)
        mock_spawn.return_value = proc
        with pytest.raises(ToolError) as exc:
            _call_tool("Shell", command="long", timeout=1)
        msg = str(exc.value)
        assert "partial-out" in msg
        assert "[STDERR] partial-err" in msg
        assert "Command timed out after 1s" in msg
        assert "[task:" not in msg
        assert proc.killed
        tasks = tm.manager.list_tasks()
        shell_tasks = [t for t in tasks if t["tool_name"] == "Shell"]
        assert shell_tasks and shell_tasks[0]["status"] == "timed_out"
        assert shell_tasks[0]["stdout"] == "partial-out"

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_background_returns_id_immediately_and_reports_output(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        proc = FakeProc(stdout=b"bg-out\r\n", wait_delay=0.25)
        mock_spawn.return_value = proc
        started = time.time()
        result = _call_tool("Shell", command="bg", background=True)
        elapsed = time.time() - started
        assert elapsed < 0.2, f"background call blocked {elapsed}s"
        tid = _task_id(result)
        assert "started in background" in result and f"task id: {tid}" in result
        assert "GetTaskStatus" in result and "CancelTask" in result
        assert _status(tid)["status"] in ("pending", "running")
        _wait_task(tid)
        info = _status(tid)
        assert info["status"] == "completed"
        assert info["stdout"] == "bg-out"
        assert info["background"] is True

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_background_nonzero_is_failed_with_output(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"o\r\n", stderr=b"e\r\n", returncode=3)
        result = _call_tool("Shell", command="bad", background=True)
        tid = _task_id(result)
        _wait_task(tid)
        info = _status(tid)
        assert info["status"] == "failed"
        assert info["exit_code"] == 3
        assert info["stdout"] == "o"
        assert info["stderr"] == "e"

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_background_command_timeout(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        proc = FakeProc(stdout=b"bt\r\n", wait_raises=10**9, wait_delay=0.05)
        mock_spawn.return_value = proc
        result = _call_tool("Shell", command="slow-bg", background=True, timeout=1)
        tid = _task_id(result)
        _wait_task(tid)
        info = _status(tid)
        assert info["status"] == "timed_out"
        assert info["error"] == "Command timed out after 1s"
        assert info["stdout"] == "bt"
        assert proc.killed

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_cancel_running_kills_process_tree(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        proc = FakeProc(stdout=b"stopped-partial\r\n", wait_raises=10**9, wait_delay=0.05)
        mock_spawn.return_value = proc
        result = _call_tool("Shell", command="sleep-forever", background=True, timeout=0)
        tid = _task_id(result)
        from winremote.taskmanager import TaskStatus
        from winremote.taskmanager import manager as task_manager

        task = task_manager.get_task_model(tid)
        assert task is not None
        deadline = time.time() + 3
        while task.status != TaskStatus.RUNNING and time.time() < deadline:
            time.sleep(0.02)
        assert task.status == TaskStatus.RUNNING
        deadline = time.time() + 2
        while not task.raw_stdout and time.time() < deadline:
            time.sleep(0.02)
        stop = _call_tool("CancelTask", task_id=f"[task:{tid}]")
        assert "Stopped task" in stop and "process tree killed" in stop
        assert proc.killed
        info = _status(f"task:{tid}")
        assert info["status"] == "cancelled"
        assert "stopped-partial" in info["stdout"]

    def test_shell_cancel_pending(self, monkeypatch, tmp_path):
        from winremote.taskmanager import ToolCategory
        from winremote.taskmanager import manager as task_manager

        monkeypatch.setenv("TEMP", str(tmp_path))
        old_sem = task_manager._thread_semaphores[ToolCategory.SHELL]
        task_manager._thread_semaphores[ToolCategory.SHELL] = threading.Semaphore(1)
        try:
            proc1 = FakeProc(wait_raises=10**9, wait_delay=0.05)
            proc2 = FakeProc(wait_raises=10**9, wait_delay=0.05)
            with patch("winremote.__main__._spawn_shell_process", side_effect=[proc1, proc2]):
                r1 = _call_tool("Shell", command="one", background=True, timeout=0)
                id1 = _task_id(r1)
                t1 = task_manager.get_task_model(id1)
                deadline = time.time() + 2
                while t1.status.value != "running" and time.time() < deadline:
                    time.sleep(0.02)
                r2 = _call_tool("Shell", command="two", background=True, timeout=0)
                id2 = _task_id(r2)
                t2 = task_manager.get_task_model(id2)
                assert t2 is not None
                deadline = time.time() + 2
                while t2.status.value != "pending" and time.time() < deadline:
                    time.sleep(0.02)
                assert t2.status.value == "pending"
                stop = _call_tool("CancelTask", task_id=id2)
                assert "Cancelled pending task" in stop
                assert t2.status.value == "cancelled"
                assert proc2.killed is False
                _call_tool("CancelTask", task_id=id1)
                _wait_task(id1)
        finally:
            task_manager._thread_semaphores[ToolCategory.SHELL] = old_sem

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_tool_timeout_returns_task_id_and_keeps_running(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import taskmanager as tm

        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setattr(tm, "MCP_TOOL_TIMEOUT_MS", 100)
        proc = FakeProc(stdout=b"slow-out\r\n", wait_delay=0.25)
        mock_spawn.return_value = proc
        started = time.time()
        result = _call_tool("Shell", command="slow", timeout=30)
        elapsed = time.time() - started
        assert 0.08 <= elapsed < 0.22, f"unexpected elapsed {elapsed}"
        tid = _task_id(result)
        assert "MCP tool timeout expired after 0.1s" in result
        assert f"task id: {tid}" in result
        _wait_task(tid)
        info = _status(tid)
        assert info["status"] == "completed"
        assert info["stdout"] == "slow-out"

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_ps_backend_args_and_encoded_command(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"ok\r\n")
        cmd = "Write-Output \"hello world\"; Write-Output 'привет'"
        result = _call_tool("Shell", command=cmd)
        assert "ok" in result
        argv = mock_spawn.call_args.args[0]
        assert argv[0] == "powershell"
        assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        assert argv[6] == "-EncodedCommand"
        assert base64.b64decode(argv[7]).decode("utf-16-le") == cmd + __main__._PS_EXIT_CODE_POSTLUDE
        assert "-Command" not in argv
        assert mock_spawn.call_args.args[1] == str(tmp_path)

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_ps7_backend_uses_pwsh(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc()
        _call_tool("Shell", command="Get-Location", backend="ps7")
        argv = mock_spawn.call_args.args[0]
        assert argv[0] == "pwsh"
        assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        assert argv[6] == "-EncodedCommand"

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_cmd_backend_raw_command_line(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"quoted\r\n")
        result = _call_tool("Shell", command='echo "quoted"', backend="cmd")
        argv = mock_spawn.call_args.args[0]
        assert isinstance(argv, str)
        assert '/d /c echo "quoted"' in argv
        assert mock_spawn.call_args.args[1] == str(tmp_path)
        assert "quoted" in result

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_cwd(self, mock_spawn, tmp_path):
        mock_spawn.return_value = FakeProc()
        wd = tmp_path / "work"
        wd.mkdir()
        _call_tool("Shell", command="pwd", cwd=str(wd))
        assert mock_spawn.call_args.args[1] == str(wd)
        # positional cwd also works (3rd argument, where working_directory used to be)
        _call_tool("Shell", "pwd", None, str(wd))
        assert mock_spawn.call_args.args[1] == str(wd)

    def test_shell_has_single_cwd_parameter(self):
        import inspect

        from winremote.__main__ import Shell

        params = inspect.signature(Shell).parameters
        assert "cwd" in params
        assert "working_directory" not in params

    def test_shell_bad_cwd(self, tmp_path):
        missing = str(tmp_path / "nope")
        with pytest.raises(ToolError, match="cwd not found or not a directory"):
            _call_tool("Shell", command="pwd", cwd=missing)

    def test_shell_unknown_backend(self):
        with pytest.raises(ToolError, match="unknown backend"):
            _call_tool("Shell", command="pwd", backend="fish")

    def test_shell_ps7_not_found(self, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_shell_is_windows", lambda: True)
        monkeypatch.setenv("ProgramFiles", str(tmp_path))
        monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setattr(__main__.shutil, "which", lambda name: None)
        with pytest.raises(ToolError, match=r"PowerShell 7 \(pwsh\.exe\) not found"):
            _call_tool("Shell", command="pwd", backend="ps7")

    def test_shell_ps7_explicit_path(self, monkeypatch, tmp_path):
        from winremote import __main__

        pwsh = tmp_path / "PowerShell" / "7" / "pwsh.exe"
        pwsh.parent.mkdir(parents=True)
        pwsh.write_text("x")
        monkeypatch.setattr(__main__, "_shell_is_windows", lambda: True)
        monkeypatch.setenv("ProgramFiles", str(tmp_path))
        kind, exe = __main__._resolve_shell_backend("ps7")
        assert kind == "ps"
        assert exe == str(pwsh)

    def test_shell_ps_unc_uses_subprocess_cwd(self, tmp_path):
        from winremote import __main__

        args, run_cwd = __main__._build_shell_invocation("ps", "powershell.exe", "Get-Location", r"\\server\share")
        assert isinstance(args, list)
        assert run_cwd == r"\\server\share"

    def test_shell_cmd_unc_uses_pushd(self, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        args, run_cwd = __main__._build_shell_invocation("cmd", "cmd.exe", "cd", r"\\server\share")
        assert isinstance(args, str)
        assert 'pushd "\\\\server\\share" & cd' in args
        assert run_cwd == str(tmp_path)

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_clixml_progress_is_not_reported_as_stderr(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        progress = (
            b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            b'<Obj S="progress" RefId="0"><TN RefId="0"><T>System.Management.Automation.PSCustomObject</T>'
            b'<T>System.Object</T></TN><MS><I64 N="SourceId">1</I64>'
            b'<PR N="Record"><AV>Preparing modules for first use.</AV>'
            b"<AI>0</AI><Nil /><PI>-1</PI><PC>-1</PC><T>Completed</T><SR>-1</SR><SD> </SD></PR></MS></Obj></Objs>"
        )
        mock_spawn.return_value = FakeProc(stdout=b"hello\r\n", stderr=progress)
        result = _call_tool("Shell", command="Write-Output 'hello'")
        assert "hello" in result and "STDERR" not in result
        info = _status(_task_id(result))
        assert info["stderr"] == ""

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_clixml_error_is_readable(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        clixml = (
            b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            b"<S S=\"Error\">Write-Error 'myerr' : myerr_x000D__x000A_</S>"
            b'<S S="Error">    + CategoryInfo          : NotSpecified: (:) [Write-Error], '
            b"WriteErrorException_x000D__x000A_</S>"
            b"</Objs>"
        )
        mock_spawn.return_value = FakeProc(stderr=clixml, returncode=1)
        result = _call_tool("Shell", command="Write-Error 'myerr'")
        assert "CLIXML" not in result
        assert "_x000D_" not in result
        assert "Write-Error 'myerr' : myerr" in result
        assert "CategoryInfo" in result
        assert "[Exit code: 1]" in result
        info = _status(_task_id(result))
        assert "CLIXML" not in info["stderr"]

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_utf8_defaults_prelude(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setattr(__main__, "_powershell_major_version", lambda exe: 5)
        mock_spawn.return_value = FakeProc(stdout=b"ok\r\n")
        _call_tool("Shell", command="Write-Output 1", utf8_defaults=True)
        argv = mock_spawn.call_args.args[0]
        encoded = base64.b64decode(argv[7]).decode("utf-16-le")
        assert "chcp 65001 > $null" in encoded
        assert "[Console]::OutputEncoding=[Text.Encoding]::UTF8" in encoded
        for key in (
            "Out-File:Encoding",
            "Set-Content:Encoding",
            "Add-Content:Encoding",
            "Get-Content:Encoding",
        ):
            assert f"$PSDefaultParameterValues['{key}']='utf8'" in encoded
        assert encoded.endswith("Write-Output 1" + __main__._PS_EXIT_CODE_POSTLUDE)

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_utf8_defaults_ps7(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setattr(__main__, "_powershell_major_version", lambda exe: 7)
        mock_spawn.return_value = FakeProc()
        _call_tool("Shell", command="Get-Content x.txt", backend="ps7", utf8_defaults=True)
        argv = mock_spawn.call_args.args[0]
        assert argv[0] == "pwsh"
        encoded = base64.b64decode(argv[7]).decode("utf-16-le")
        assert "chcp 65001 > $null" in encoded
        assert "[Console]::OutputEncoding=[Text.Encoding]::UTF8" in encoded
        assert "Get-Content:Encoding" in encoded

    def test_shell_utf8_defaults_ps2_error(self, monkeypatch):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_powershell_major_version", lambda exe: 2)
        with pytest.raises(ToolError, match=r"utf8_defaults is not supported on PowerShell 2\.0"):
            _call_tool("Shell", command="1", utf8_defaults=True)

    def test_shell_utf8_defaults_unknown_version(self, monkeypatch):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_powershell_major_version", lambda exe: 0)
        with pytest.raises(ToolError, match="could not determine PowerShell version"):
            _call_tool("Shell", command="1", utf8_defaults=True)

    def test_shell_utf8_defaults_cmd_error(self):
        with pytest.raises(ToolError, match="only supported for PowerShell backends"):
            _call_tool("Shell", command="echo 1", backend="cmd", utf8_defaults=True)

    def test_powershell_major_version_probe_and_cache(self, monkeypatch):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_shell_is_windows", lambda: True)
        monkeypatch.setattr(__main__, "_PS_MAJOR_CACHE", {})
        mock_run = MagicMock(return_value=MagicMock(stdout=b"2\r\n", stderr=b"", returncode=0))
        monkeypatch.setattr(__main__.subprocess, "run", mock_run)
        assert __main__._powershell_major_version(r"C:\PowerShell.exe") == 2
        assert __main__._powershell_major_version(r"C:\PowerShell.exe") == 2
        assert mock_run.call_count == 1
        argv = mock_run.call_args.args[0]
        assert argv[0] == r"C:\PowerShell.exe"
        assert "-EncodedCommand" in argv

    def test_powershell_major_version_cached_directly(self, monkeypatch):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_shell_is_windows", lambda: True)
        monkeypatch.setattr(__main__, "_PS_MAJOR_CACHE", {"C:\\\\PowerShell.exe": 2})
        mock_run = MagicMock()
        monkeypatch.setattr(__main__.subprocess, "run", mock_run)
        assert __main__._powershell_major_version("C:\\\\PowerShell.exe") == 2
        mock_run.assert_not_called()


class TestShellUnicodeSafeDecode:
    """CP866 output/stderr must be decoded without loss (default-CP Windows)."""

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_cp866_output_decoded(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout="строка".encode("cp866") + b"\r\n")
        result = _call_tool("Shell", command="Write-Output 'строка'")
        assert "строка" in result

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_cp866_stderr_decoded(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stderr="ошибка".encode("cp866") + b"\r\n", returncode=1)
        result = _call_tool("Shell", command="bad")
        assert "STDERR" in result and "ошибка" in result

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_utf8_output_decoded(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout="Привет".encode("utf-8"))
        result = _call_tool("Shell", command="Write-Output 'Привет'")
        assert "Привет" in result

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_console_hint_strict(self, mock_spawn, monkeypatch, tmp_path):
        import ctypes

        monkeypatch.setenv("TEMP", str(tmp_path))
        fake_kernel32 = MagicMock()
        fake_kernel32.GetConsoleOutputCP.return_value = 866
        monkeypatch.setattr(ctypes, "windll", MagicMock(kernel32=fake_kernel32), raising=False)
        mock_spawn.return_value = FakeProc(stdout="Школа".encode("cp866"))
        result = _call_tool("Shell", command="Write-Output 'Школа'")
        assert "Школа" in result

    @patch("winremote.__main__._spawn_shell_process")
    def test_shell_console_hint_near_miss_keeps_hex(self, mock_spawn, monkeypatch, tmp_path):
        import ctypes

        monkeypatch.setenv("TEMP", str(tmp_path))
        fake_kernel32 = MagicMock()
        fake_kernel32.GetConsoleOutputCP.return_value = 1251
        monkeypatch.setattr(ctypes, "windll", MagicMock(kernel32=fake_kernel32), raising=False)
        mock_spawn.return_value = FakeProc(stdout="Привет".encode("cp1251") + b"\x98!")
        result = _call_tool("Shell", command="Write-Output 'Привет'")
        assert "Привет\\x98!" in result


class TestShellHelpers:
    def test_decode_ps_stderr_progress_only(self):
        from winremote.__main__ import _decode_ps_stderr

        data = (
            b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            b'<Obj S="progress" RefId="0"><MS><PR N="Record">'
            b"<AV>Preparing modules for first use.</AV></PR></MS></Obj></Objs>"
        )
        assert _decode_ps_stderr(data) == ""

    def test_decode_ps_stderr_entities_and_escapes(self):
        from winremote.__main__ import _decode_ps_stderr

        data = b'#< CLIXML\r\n<Objs><S S="Error">no_such_x005F_xyz &lt;&lt;&lt;&lt; &amp;&amp;</S></Objs>'
        out = _decode_ps_stderr(data)
        assert out.strip() == "no_such_xyz <<<< &&"
        assert "CLIXML" not in out

    def test_decode_ps_stderr_ps7_ansi_error(self):
        from winremote.__main__ import _decode_ps_stderr

        data = (
            b'#< CLIXML\r\n<Objs><S S="Error">'
            b"_x001B_[31;1mWrite-Error: _x001B_[31;1mmyerr_x001B_[0m_x000D__x000A_</S></Objs>"
        )
        out = _decode_ps_stderr(data)
        assert out.strip() == "Write-Error: myerr"
        assert "\x1b" not in out

    def test_decode_ps_stderr_warning(self):
        from winremote.__main__ import _decode_ps_stderr

        data = b'#< CLIXML\r\n<Objs><S S="warning">mywarn</S></Objs>'
        assert _decode_ps_stderr(data) == "WARNING: mywarn\n"

    def test_decode_ps_stderr_cp866_hint(self):
        from winremote.__main__ import _decode_ps_stderr

        text = '#< CLIXML\r\n<Objs><S S="Error">\u041e\u0448\u0438\u0431\u043a\u0430_x000D__x000A_</S></Objs>'
        out = _decode_ps_stderr(text.encode("cp866"), hint="cp866")
        assert out.strip() == "\u041e\u0448\u0438\u0431\u043a\u0430"

    def test_decode_ps_stderr_plain_text(self):
        from winremote.__main__ import _decode_ps_stderr

        assert _decode_ps_stderr(b"plain error") == "plain error"
        assert _decode_ps_stderr(b"") == ""
        assert _decode_ps_stderr(None) == ""

    def test_default_shell_cwd_prefers_appdata_temp(self, monkeypatch, tmp_path):
        from winremote.__main__ import _resolve_shell_working_directory

        appdata = tmp_path / "AppData" / "Local"
        (appdata / "Temp").mkdir(parents=True)
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.setenv("LOCALAPPDATA", str(appdata))
        monkeypatch.setenv("TEMP", str(other))
        monkeypatch.setenv("TMP", str(other))
        assert _resolve_shell_working_directory("") == str(appdata / "Temp")

    def test_default_shell_cwd_falls_back_to_temp(self, monkeypatch, tmp_path):
        from winremote.__main__ import _resolve_shell_working_directory

        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        monkeypatch.setenv("TEMP", str(tmp_path))
        assert _resolve_shell_working_directory("") == str(tmp_path)

    def test_resolve_shell_cwd_expands_vars(self, monkeypatch, tmp_path):
        from winremote.__main__ import _resolve_shell_working_directory

        target = tmp_path / "sub"
        target.mkdir()
        monkeypatch.setenv("MY_SHELL_DIR", str(target))
        assert _resolve_shell_working_directory("$MY_SHELL_DIR") == str(target)

    def test_first_shell_executable_windows_missing(self, monkeypatch):
        from winremote import __main__

        monkeypatch.setattr(__main__, "_shell_is_windows", lambda: True)
        monkeypatch.setattr(__main__.shutil, "which", lambda name: None)
        with pytest.raises(ToolError, match="not found; looked at"):
            __main__._first_shell_executable([], "pwsh", "PowerShell 7 (pwsh.exe)")

    def test_first_shell_executable_prefers_explicit(self, tmp_path):
        from winremote.__main__ import _first_shell_executable

        exe = tmp_path / "pwsh.exe"
        exe.write_text("x")
        assert _first_shell_executable([str(tmp_path / "missing.exe"), str(exe)], "pwsh", "PS7") == str(exe)

    def test_effective_timeout_defaults(self):
        from winremote.__main__ import _effective_shell_timeout

        assert _effective_shell_timeout(None, False) == 30
        assert _effective_shell_timeout(None, True) == 90
        assert _effective_shell_timeout(15, True) == 15
        assert _effective_shell_timeout(0, True) == 0
        assert _effective_shell_timeout(30, False) == 30

    def test_effective_timeout_invalid(self):
        from winremote.__main__ import _effective_shell_timeout

        with pytest.raises(ToolError, match="timeout must be an integer"):
            _effective_shell_timeout("abc", False)

    def test_task_id_normalization(self):
        from winremote.taskmanager import normalize_task_id

        assert normalize_task_id("abc123") == "abc123"
        assert normalize_task_id("task:abc123") == "abc123"
        assert normalize_task_id("[task:abc123] output") == "abc123"
        assert normalize_task_id("  [task:abc123]  ") == "abc123"

    def test_cancel_generic_task_unchanged(self):
        from winremote import __main__
        from winremote.taskmanager import manager as task_manager

        task = task_manager.create_task("Click")
        out = __main__.CancelTask(task.task_id)
        assert "Cancelled task" in out
        assert task.status.value == "cancelled"


class TestScrape:
    @patch("urllib.request.build_opener")
    def test_scrape_success(self, mock_build_opener, monkeypatch):
        import socket

        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<html><body><h1>Hello</h1></body></html>"
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_build_opener.return_value.open.return_value = mock_resp
        result = _call_tool("Scrape", url="https://example.com")
        assert "Hello" in result or "task:" in result

    def test_scrape_error(self):
        with patch("urllib.request.build_opener", side_effect=Exception("network error")):
            with pytest.raises(ToolError, match="Scrape error"):
                _call_tool("Scrape", url="https://bad.url")


class TestApp:
    @patch("winremote.__main__.desktop")
    def test_app_launch(self, mock_desktop):
        mock_desktop.launch_app.return_value = "Launched notepad"
        result = _call_tool("App", action="launch", name="notepad")
        assert "Launched" in result or "task:" in result

    def test_app_unknown_action(self):
        with pytest.raises(ToolError, match="Unknown action"):
            _call_tool("App", action="unknown")


class TestShellExitCode:
    @patch("winremote.__main__._spawn_shell_process")
    def test_ps_native_exit_code_propagated_via_postlude(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"hi\r\n", returncode=5)
        cmd = 'cmd /c "echo hi & exit 5"'
        result = _call_tool("Shell", command=cmd)
        tid = _task_id(result)
        assert "hi" in result and "[Exit code: 5]" in result
        encoded = base64.b64decode(mock_spawn.call_args.args[0][7]).decode("utf-16-le")
        assert encoded.endswith(cmd + __main__._PS_EXIT_CODE_POSTLUDE)
        assert "$LASTEXITCODE" in encoded
        info = _status(tid)
        assert info["status"] == "failed" and info["exit_code"] == 5

    @patch("winremote.__main__._spawn_shell_process")
    def test_ps_postlude_is_noop_for_success(self, mock_spawn, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"ok\r\n", returncode=0)
        result = _call_tool("Shell", command="Write-Output ok")
        assert "ok" in result and "[Exit code" not in result
        assert (
            base64.b64decode(mock_spawn.call_args.args[0][7])
            .decode("utf-16-le")
            .endswith("Write-Output ok" + __main__._PS_EXIT_CODE_POSTLUDE)
        )
        assert _status(_task_id(result))["status"] == "completed"

    @patch("winremote.__main__._spawn_shell_process")
    def test_cmd_native_exit_code_unchanged(self, mock_spawn, monkeypatch, tmp_path):
        monkeypatch.setenv("TEMP", str(tmp_path))
        mock_spawn.return_value = FakeProc(stdout=b"hi\r\n", returncode=5)
        result = _call_tool("Shell", command="echo hi & exit 5", backend="cmd")
        assert "hi" in result and "[Exit code: 5]" in result
        assert isinstance(mock_spawn.call_args.args[0], str)
        assert "$LASTEXITCODE" not in mock_spawn.call_args.args[0]

    def test_build_ps_invocation_prelude_plus_postlude(self, monkeypatch, tmp_path):
        from winremote import __main__

        monkeypatch.setenv("TEMP", str(tmp_path))
        args, _ = __main__._build_shell_invocation(
            "ps", "powershell.exe", "Write-Output 1", str(tmp_path), utf8_defaults=True
        )
        decoded = base64.b64decode(args[-1]).decode("utf-16-le")
        assert decoded.startswith(__main__._PS_UTF8_DEFAULTS_PRELUDE)
        assert decoded.endswith("Write-Output 1" + __main__._PS_EXIT_CODE_POSTLUDE)
