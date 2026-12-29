# API Reference

## Available Tools

WinRemote MCP provides 40+ tools organized into categories. All tools return structured responses with task IDs for monitoring.

## Desktop Control

### Snapshot
Capture screenshot with optional compression and window information.

**Parameters:**
- `quality` (int, 1-100): JPEG quality, default 85
- `max_width` (int): Resize width while preserving aspect ratio
- `monitor` (int): Monitor number (1, 2, etc.), default captures all

**Returns:**
- Base64 encoded JPEG image
- Window list with titles and positions
- UI element information

**Example:**
```json
{
  "tool": "Snapshot",
  "arguments": {
    "quality": 90,
    "max_width": 1920,
    "monitor": 1
  }
}
```

### Click
Perform mouse clicks at specified coordinates.

**Parameters:**
- `x` (int): X coordinate
- `y` (int): Y coordinate  
- `button` (str): "left", "right", or "middle", default "left"
- `clicks` (int): Number of clicks, default 1
- `action` (str): "click", "double", or "hover", default "click"

**Example:**
```json
{
  "tool": "Click", 
  "arguments": {
    "x": 500,
    "y": 300,
    "button": "left",
    "clicks": 2
  }
}
```

### Type
Type text at current cursor position or specified coordinates.

**Parameters:**
- `text` (str): Text to type
- `x` (int, optional): X coordinate to click before typing
- `y` (int, optional): Y coordinate to click before typing
- `interval` (float): Delay between keystrokes, default 0.01

### Scroll
Scroll vertically or horizontally.

**Parameters:**
- `x` (int): X coordinate for scroll center
- `y` (int): Y coordinate for scroll center
- `direction` (str): "up", "down", "left", "right"
- `clicks` (int): Number of scroll steps, default 3

### Move
Move mouse cursor or perform drag operations.

**Parameters:**
- `x` (int): Target X coordinate
- `y` (int): Target Y coordinate
- `drag` (bool): Whether to drag (hold button), default false
- `duration` (float): Movement duration in seconds, default 0.5

### Shortcut
Execute keyboard shortcuts.

**Parameters:**
- `keys` (str): Key combination (e.g., "ctrl+c", "alt+tab", "win+r")

**Examples:**
- `"ctrl+c"` - Copy
- `"alt+tab"` - Switch windows
- `"win+r"` - Run dialog
- `"ctrl+shift+esc"` - Task Manager

## Window Management

### FocusWindow
Bring a window to the foreground by title match.

**Parameters:**
- `title` (str): Window title (supports partial/fuzzy matching)

### MinimizeAll
Minimize all windows (equivalent to Win+D).

### App
Launch, focus, or resize applications.

**Parameters:**
- `action` (str): "launch", "focus", or "resize"
- `target` (str): Application name or executable path
- `width` (int, optional): Window width for resize
- `height` (int, optional): Window height for resize

## File Operations

### FileRead
Read text file contents.

**Parameters:**
- `path` (str): File path (supports environment variables)
- `encoding` (str, optional): Text encoding, default `"utf-8"`; `"auto"` is an alias. With the default/`"auto"`, UTF-8, UTF-16 and UTF-32 BOMs are auto-detected and stripped. Explicit encodings (e.g. `"cp1251"`, `"utf-16-le"`) are used as-is. Use `"binary"` for base64 output (no BOM handling).

### FileWrite
Write content to a file.

**Parameters:**
- `path` (str): File path
- `content` (str): Content to write
- `encoding` (str): Text encoding, default "utf-8"
- `append` (bool): Append to file, default false

### FileList
List directory contents.

**Parameters:**
- `path` (str): Directory path
- `pattern` (str, optional): File pattern filter (e.g., "*.txt")
- `recursive` (bool): Include subdirectories, default false

### FileSearch
Search for files by name pattern.

**Parameters:**
- `path` (str): Search root directory
- `pattern` (str): File name pattern (supports wildcards)
- `recursive` (bool): Search subdirectories, default true

### FileDownload
Download file as base64 (for binary files).

**Parameters:**
- `path` (str): File path
- `max_size` (int): Maximum file size in bytes, default 10MB

### FileUpload
Upload file from base64 data.

**Parameters:**
- `path` (str): Destination file path
- `data` (str): Base64 encoded file content
- `overwrite` (bool): Overwrite existing file, default false

## System Administration

### Shell
Execute a command using the selected Windows shell backend.

**Parameters:**
- `command` (str): Command to execute (PowerShell syntax for `ps`/`ps7`, cmd.exe syntax for `cmd`)
- `timeout` (int | null, optional): Command execution timeout in seconds. Defaults to **30** for foreground calls and **90** for background calls (`background=true`); `0` means no command timeout. Slot/queue wait is not counted.
- `cwd` (str, optional): Working directory to run in; defaults to **AppData temp** (`%LOCALAPPDATA%\Temp`; falls back to `%TEMP%`/`%TMP%` if unavailable); `~`/env vars expanded
- `backend` (str, optional): `ps` (Windows PowerShell 5.1, default), `ps7` (PowerShell 7 / `pwsh`), or `cmd` (`cmd.exe`)
- `utf8_defaults` (bool, optional): When `true`, PowerShell file cmdlets and redirections default to UTF-8 (`Out-File`, `Set-Content`, `Add-Content`, `Get-Content`) and the **console output code page is switched to UTF-8** (`chcp 65001` + `[Console]::OutputEncoding=[Text.Encoding]::UTF8`), so CJK, emoji and typographic characters (`中文 测试`, `✅`, `—`, `∑ ≈ ± → ✓`) survive on legacy-CP consoles. Default `false` keeps native PowerShell defaults. Requires PowerShell 3.0+ (`ps`/`ps7`); PowerShell 2.0 and `cmd` raise a clear error. Note: the console code page is shared and persists for subsequent Shell calls until changed back.
- `background` (bool, optional): When `true`, start the command in the background and return immediately with its task ID. Use `GetTaskStatus(task_id)` for status/stdout/stderr and `CancelTask(task_id)` to stop the process tree. Default `false`.

**Notes:**
- `ps`/`ps7` run with `-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass` and pass the command via `-EncodedCommand` (base64 UTF-16LE). Commands that prompt for input (`Read-Host`, etc.) fail under `-NonInteractive`.
- `ps7` is located by explicit install paths (`C:\Program Files\PowerShell\7\pwsh.exe`, etc.), not `PATH`; it requires PowerShell 7 to be installed. `ps` explicitly resolves native Windows PowerShell 5.1 (`C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`).
- `cmd` runs `cmd.exe /d /c` with a raw command line and preserves native exit codes. UNC working directories are handled with `pushd` (cmd cannot `cd /d` to a UNC path).
- PowerShell CLIXML progress noise and ANSI escapes are stripped from stderr; errors/warnings are returned as readable text under `[STDERR]`.
- Encoding: Shell output is decoded from UTF-8 / console code page / CP866 / CP1251 automatically; Windows system-wide UTF-8 is not required. With `utf8_defaults=true`, PowerShell 5.1 writes UTF-8 **with BOM**, PowerShell 7 writes UTF-8 without BOM, and `Get-Content` defaults to UTF-8. PowerShell 2.0 has no `$PSDefaultParameterValues`, so `utf8_defaults=true` fails on PS2.0 (use explicit `-Encoding UTF8` or BOM files); `cmd` output is decoded from its native code page (usually CP866).
- **Foreground MCP tool timeout:** foreground calls wait up to `WINREMOTE_MCP_TOOL_TIMEOUT_MS` (default 59000 ms, `0` disables). If it expires, the command keeps running and the response is a normal result containing `MCP tool timeout expired after Ns; task id: <id> ...` (plus partial stdout/stderr if available); continue with `GetTaskStatus` / `CancelTask`.
- **Command timeout / errors:** when the `timeout` argument fires, the process tree is killed and a `ToolError` is raised whose text includes any partial stdout/stderr and `Command timed out after Ns` (no task ID in the error). Unexpected execution errors likewise raise a `ToolError` with partial stdout/stderr.
- Non-zero exit codes are reported as `[Exit code: N]` in the normal result text (not raised as tool errors); the task status is `failed` with `exit_code` and stored stdout/stderr.
- **Exit codes with `ps`/`ps7`:** PowerShell normally returns 0/1 for native failures; Shell appends a postlude that propagates a non-zero `$LASTEXITCODE` left by the command (`if ($LASTEXITCODE -ne $null -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`). So `cmd /c "echo hi & exit 5"` reports `[Exit code: 5]`, not `1`. For an exact code, end the command with the native command or `exit $LASTEXITCODE`; commands ending with `exit N` keep `N`. `cmd` backend returns native codes directly.
- Background and foreground Shell calls share the SHELL semaphore pool (`CATEGORY_LIMITS_SHELL`, default 10); background tasks queue as `pending` when the pool is full.

### ListProcesses
List running processes with resource usage.

**Parameters:**
- `sort_by` (str): Sort field ("cpu", "memory", "name"), default "cpu"
- `limit` (int): Maximum number of processes, default 20

### KillProcess
Terminate a process by PID or name.

**Parameters:**
- `target` (str): Process PID (number) or name
- `force` (bool): Force kill, default false

### GetSystemInfo
Retrieve system information.

**Returns:**
- OS version and architecture
- CPU information and usage
- Memory statistics
- Disk space
- Network interfaces

### RegRead
Read Windows Registry value.

**Parameters:**
- `key` (str): Registry key path (e.g., "HKEY_LOCAL_MACHINE\\SOFTWARE\\...")
- `value` (str, optional): Value name (empty for default)

### RegWrite
Write Windows Registry value.

**Parameters:**
- `key` (str): Registry key path
- `value` (str): Value name
- `data` (str): Value data
- `type` (str): Value type ("REG_SZ", "REG_DWORD", etc.)

## Service Management

### ServiceList
List Windows services.

**Parameters:**
- `status` (str, optional): Filter by status ("running", "stopped", "all")

### ServiceStart
Start a Windows service.

**Parameters:**
- `name` (str): Service name

### ServiceStop
Stop a Windows service.

**Parameters:**
- `name` (str): Service name

## Scheduled Tasks

### TaskList
List Windows scheduled tasks.

**Parameters:**
- `folder` (str, optional): Task folder path, default "\"

### TaskCreate
Create a Windows scheduled task.

**Parameters:**
- `name` (str): Task name
- `command` (str): Command to execute
- `trigger` (str): When to run ("startup", "daily", "weekly", etc.)
- `user` (str, optional): User account, default current user

### TaskDelete
Delete a Windows scheduled task.

**Parameters:**
- `name` (str): Task name
- `folder` (str, optional): Task folder, default "\"

## Network Tools

### Ping
Ping a host to test connectivity.

**Parameters:**
- `host` (str): Hostname or IP address
- `count` (int): Number of ping attempts, default 4
- `timeout` (int): Timeout in seconds, default 5

### PortCheck
Check if a TCP port is open on a host.

**Parameters:**
- `host` (str): Hostname or IP address
- `port` (int): Port number
- `timeout` (int): Connection timeout, default 5

### NetConnections
List active network connections.

**Parameters:**
- `limit` (int): Maximum connections to return, default 50
- `filter` (str, optional): Filter by protocol ("tcp", "udp")

## Advanced Features

### OCR
Extract text from screen regions using OCR.

**Parameters:**
- `x1` (int): Top-left X coordinate
- `y1` (int): Top-left Y coordinate  
- `x2` (int): Bottom-right X coordinate
- `y2` (int): Bottom-right Y coordinate
- `lang` (str): OCR language, default "eng"

**Supported Languages:**
- `eng` - English
- `chi_sim` - Chinese Simplified
- `jpn` - Japanese
- `kor` - Korean
- Many more...

### ScreenRecord
Record screen activity as animated GIF.

**Parameters:**
- `duration` (int): Recording duration in seconds (2-10)
- `fps` (int): Frames per second, default 5
- `x` (int, optional): Recording region X
- `y` (int, optional): Recording region Y
- `width` (int, optional): Recording region width
- `height` (int, optional): Recording region height

### AnnotatedSnapshot
Take screenshot with numbered labels on interactive UI elements.

**Parameters:**
- `quality` (int): JPEG quality, default 85
- `max_width` (int, optional): Resize width

**Returns:**
- Annotated screenshot with red numbered labels
- List of UI elements with coordinates and descriptions

## Task Management

### GetRunningTasks
List all currently active (running/pending) tasks, including Shell tasks with PID and command.

**Returns:**
- Task IDs and status (`pending` / `running`) for active tasks
- Duration with units (e.g. `1.49s`, `12ms`)
- Task type; for Shell also PID and command

### GetTaskStatus
Get detailed information about a specific task, or list recent tasks when `task_id` is empty.

**Parameters:**
- `task_id` (str, optional): Task ID to query; accepts a raw ID, `task:<id>` or `[task:<id>] ...` (empty lists recent tasks).

**Returns (JSON):**
- Common fields: `task_id`, `tool_name`, `category`, `status` (`pending` / `running` / `completed` / `failed` / `timed_out` / `cancelled`), `duration` (human-readable with units: `"1.49s"`, `"12ms"`, `"0ms"`), `duration_ms` (integer milliseconds; `null` while pending), `error`.
- For Shell tasks: `command`, `backend`, `background`, `pid`, `exit_code`, `stdout`, `stderr` (stdout/stderr include partial output while running; each stream is capped at 100 KB with a `[... truncated at 100KB]` marker).
- For other tools (Snapshot, FileRead, ListProcesses, …): `output` (text result; for image+text results, text parts plus `[image: <mime>]` markers — base64 image data is not duplicated), `images` (number of image parts), `output_truncated` (bool; `output` is capped at 100 KB with `[... truncated at 100KB]`). So `GetTaskStatus` for a Snapshot task shows the text summary and image count, not just metadata.

### CancelTask
Stop a running or pending task. For Shell tasks this terminates the process tree (including child processes) and records partial stdout/stderr; pending Shell tasks are cancelled before start. For non-Shell tasks the legacy cancellation flag behaviour is preserved.

**Parameters:**
- `task_id` (str): Task ID to stop; accepts a raw ID, `task:<id>` or `[task:<id>] ...`

## Clipboard Operations

### GetClipboard
Read current clipboard content.

**Returns:**
- Text content from clipboard

### SetClipboard
Write content to clipboard.

**Parameters:**
- `text` (str): Text to copy to clipboard

## Notification System

### Notification
Display Windows toast notification.

**Parameters:**
- `title` (str): Notification title
- `message` (str): Notification message
- `duration` (int): Display duration in seconds, default 5

## Event Log

### EventLog
Read Windows Event Log entries.

**Parameters:**
- `log_name` (str): Log name ("System", "Application", "Security")
- `level` (str, optional): Filter by level ("Error", "Warning", "Information")
- `limit` (int): Maximum entries, default 10
- `hours` (int): Look back hours, default 24

## Authentication

For HTTP transport, include the Authorization header:

```http
Authorization: Bearer your-secret-key
```

The `/health` endpoint is always accessible without authentication.

## Error Responses

All tools return consistent error responses:

```json
{
  "success": false,
  "error": "Detailed error message",
  "task_id": "abc123"
}
```

## Response Format

Successful tool responses include:

```json
{
  "success": true,
  "result": "Tool-specific result data",
  "task_id": "abc123",
  "duration_ms": 150
}
```
