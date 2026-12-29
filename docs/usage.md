# Usage Guide

## Starting the Server

### Basic Usage

```bash
# Start MCP server (localhost only)
winremote-mcp

# Start with custom port
winremote-mcp --port 8091

# Start with hot reload (development)
winremote-mcp --reload
```

### Remote Access

```bash
# Enable remote access with authentication
winremote-mcp --host 0.0.0.0 --auth-key "your-secret-key"

# Custom port and auth
winremote-mcp --host 0.0.0.0 --port 8090 --auth-key "secure-token-123"
```

### Environment Variables

```bash
# Set auth key via environment
set WINREMOTE_AUTH_KEY=my-secret-key
winremote-mcp --host 0.0.0.0

# Linux/macOS style
export WINREMOTE_AUTH_KEY=my-secret-key
winremote-mcp --host 0.0.0.0
```

Per-category concurrency limits can be overridden with environment variables
(defaults: `DESKTOP=1`, `FILE=5`, `QUERY=10`, `SHELL=10`, `NETWORK=5`). Values
must be positive integers and are read once at startup:

```bash
# Allow up to 5 concurrent Shell (and Scrape) calls instead of 10
set CATEGORY_LIMITS_SHELL=5
winremote-mcp --host 0.0.0.0
```

Available variables: `CATEGORY_LIMITS_DESKTOP`, `CATEGORY_LIMITS_FILE`,
`CATEGORY_LIMITS_QUERY`, `CATEGORY_LIMITS_SHELL`, `CATEGORY_LIMITS_NETWORK`.
Unset or empty variables fall back to the defaults; invalid values abort startup
with a clear error.

Foreground Shell calls also respect `WINREMOTE_MCP_TOOL_TIMEOUT_MS` (milliseconds,
default **59000**, `0` disables): it is the maximum time a foreground `Shell` call
waits before returning control. With a 60 s MCP bridge timeout, 59 s leaves a
1–2 s margin. Set it in `start_mcp.bat` (or the service environment) before
starting the server:

```bat
set WINREMOTE_MCP_TOOL_TIMEOUT_MS=59000
set CATEGORY_LIMITS_SHELL=10
```

### Background Shell tasks

For long-running commands use `Shell(..., background=true)`; it returns immediately
with a task ID (`[task:<id>] started in background ...`). The default command
timeout in background mode is 90 s (`timeout=0` disables it).

- `GetTaskStatus(task_id)` — JSON status, `duration` with units (`1.49s`/`12ms`) and
  `duration_ms`; Shell tasks expose `exit_code`/`stdout`/`stderr`, other tools expose
  `output`/`images`/`output_truncated` (also accepts `task:<id>` / `[task:<id>] ...`;
  partial Shell output is available while running).
- `CancelTask(task_id)` — stops a running Shell task (kills the process tree) or
  cancels a pending (queued) one.
- `GetRunningTasks()` — lists pending/running tasks with PID and command.
- If a **foreground** Shell call exceeds `WINREMOTE_MCP_TOOL_TIMEOUT_MS`, it is not
  killed: the response says `MCP tool timeout expired after Ns; task id: <id> ...`
  and the command keeps running as a task; use `GetTaskStatus` / `CancelTask`.
- If the `timeout` argument expires, the process tree is killed and a `ToolError`
  with partial stdout/stderr and `Command timed out after Ns` is returned (no task
  ID in the error).
- Background and foreground Shell calls share the SHELL pool
  (`CATEGORY_LIMITS_SHELL`, default 10); excess background tasks wait as `pending`.

### Encoding without system-wide UTF-8

Windows does not need the system-wide "Beta: Use Unicode UTF-8" option for
winremote: `Shell` sends commands as Unicode (`-EncodedCommand` / raw command line)
and decodes output from UTF-8, the console code page, CP866, or CP1251.

- **PowerShell 5.1 defaults are not UTF-8** on a default Russian Windows
  (`Set-Content` → CP1251, `Out-File`/`>` → UTF-16LE, `Get-Content` reads UTF-8
  without BOM as CP1251, `.ps1` without BOM is parsed as CP1251). Pass
  `utf8_defaults=true` to `Shell` to make `Out-File`, `Set-Content`,
  `Add-Content` and `Get-Content` default to UTF-8 in that call and switch the
  console output to UTF-8 (`chcp 65001` + `[Console]::OutputEncoding=UTF8`), so
  CJK/emoji/typographic output (`中文 测试`, `✅`, `—`, `∑ ≈ ± → ✓`) survives on
  legacy-CP consoles (the shared console stays UTF-8 for subsequent calls until
  changed back). PS5.1 then writes UTF-8 with BOM; PowerShell 7 writes UTF-8
  without BOM by default.
  `$PSDefaultParameterValues` requires PowerShell 3.0+: `utf8_defaults=true`
  raises a tool error on PowerShell 2.0 (e.g. w7) — use explicit `-Encoding`
  or BOM files there. `cmd` has no such switch; keep its native CP866 output
  (decoded automatically) or write files via PowerShell/`FileWrite`.
- **Scripts:** on PowerShell 5.1 save `.ps1` with UTF-8 BOM (e.g.
  `FileWrite(..., encoding="utf-8-sig")`) or use PowerShell 7, which reads
  UTF-8 without BOM. PowerShell 2.0 also needs BOM or ASCII.
- **Files:** `FileWrite` defaults to UTF-8; `FileRead` auto-detects and strips
  UTF-8/UTF-16/UTF-32 BOMs for the default (`"utf-8"`) or `"auto"` encoding,
  and uses explicit encodings as-is. `Get-Content`/`Set-Content` on PS5.1
  read/write UTF-8 when `utf8_defaults=true`; without it pass `-Encoding UTF8`
  explicitly.

## MCP Client Configuration

### Claude Desktop

Edit your `claude_desktop_config.json`:

**Local (stdio transport):**
```json
{
  "mcpServers": {
    "winremote": {
      "command": "winremote-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

**Remote (HTTP transport):**
```json
{
  "mcpServers": {
    "winremote": {
      "type": "streamable-http",
      "url": "http://192.168.1.100:8090/mcp",
      "headers": {
        "Authorization": "Bearer your-secret-key"
      }
    }
  }
}
```

### OpenClaw

Add to your OpenClaw skill configuration:

```json
{
  "mcpServers": {
    "winremote": {
      "type": "streamable-http",
      "url": "http://localhost:8090/mcp"
    }
  }
}
```

### Cursor

Create/edit `.cursor/mcp.json` in your project:

```json
{
  "mcpServers": {
    "winremote": {
      "command": "winremote-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

## Common Usage Examples

### Basic Desktop Automation

```python
# Example MCP client commands (via Claude/AI agent):

# Take a screenshot
"Take a screenshot of the current desktop"

# Click at specific coordinates  
"Click at position 500, 300"

# Type text
"Type 'Hello World' at the current cursor position"

# Use keyboard shortcuts
"Press Ctrl+C to copy"

# Launch application
"Open notepad"
```

### File Operations

```python
# Read a file
"Read the contents of C:\\Users\\username\\Desktop\\notes.txt"

# Write to a file
"Write 'New content' to C:\\temp\\output.txt"

# List directory contents
"List all files in C:\\Users\\username\\Documents"

# Search for files
"Find all .pdf files in C:\\Documents"
```

### System Administration

```python
# Get system information
"Show current system information including CPU and memory usage"

# List running processes
"List all running processes with CPU and memory usage"

# Manage Windows services
"List all Windows services"
"Start the Windows Update service"
"Stop the Windows Update service"

# Registry operations
"Read the registry key HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion"
"Set registry value HKEY_CURRENT_USER\\Software\\MyApp\\Setting to 'value'"
```

### Advanced Features

```python
# OCR text extraction
"Extract text from the screen region at coordinates 100,100 to 500,400"

# Screen recording
"Record a 5-second screen recording as an animated GIF"

# Annotated screenshot
"Take an annotated screenshot showing numbered labels on all clickable elements"

# Multi-monitor support  
"Take a screenshot of monitor 2"
```

## Auto-Start Configuration

### Windows Scheduled Task

```bash
# Install as Windows scheduled task (runs on startup)
winremote-mcp install

# Remove scheduled task
winremote-mcp uninstall

# Check if installed
winremote-mcp status
```

The scheduled task runs with these default settings:
- **Trigger**: At system startup
- **User**: Current user account
- **Command**: `winremote-mcp --host 127.0.0.1`

### Custom Auto-Start

Create a batch file for custom startup:

```batch
@echo off
cd /d "C:\path\to\your\project"
winremote-mcp --host 0.0.0.0 --auth-key "your-key" --port 8090
pause
```

Add this batch file to Windows startup folder:
- Press `Win+R`, type `shell:startup`, press Enter
- Copy your batch file to the opened folder

## Security Best Practices

### Network Security

```bash
# ✅ Good: Localhost only (default)
winremote-mcp

# ✅ Good: Remote with authentication
winremote-mcp --host 0.0.0.0 --auth-key "strong-random-key-123"

# ❌ Bad: Remote without authentication
winremote-mcp --host 0.0.0.0  # Anyone on network has full access!
```

### Authentication

```bash
# Generate strong auth key
python -c "import secrets; print(secrets.token_urlsafe(32))"

# Use environment variable (recommended)
set WINREMOTE_AUTH_KEY=xvYz9pQmN4kLwR2sE8tU6vX1cF3nH7bA

# Start with auth
winremote-mcp --host 0.0.0.0
```

### Firewall Configuration

Windows Defender Firewall rules:
```powershell
# Allow on private networks only
netsh advfirewall firewall add rule name="WinRemote MCP" dir=in action=allow protocol=TCP localport=8090 profile=private

# Block on public networks
netsh advfirewall firewall add rule name="WinRemote MCP Block Public" dir=in action=block protocol=TCP localport=8090 profile=public
```

## Health Monitoring

### Health Endpoint

```bash
# Check server status
curl http://localhost:8090/health

# Expected response
{"status":"ok","version":"0.4.4"}
```

### Task Management

```python
# Monitor running tasks (via MCP client)
"Show all currently running tasks"
"Get status of task abc123"
"Cancel task def456"
```

## Performance Optimization

### Concurrency Settings

WinRemote MCP automatically manages concurrency:
- **Desktop tools** (mouse, keyboard, screenshot): Exclusive (one at a time)
- **File tools**: Up to 3 concurrent
- **Query tools** (processes, system info): Up to 5 concurrent
- **Shell tools**: Up to 2 concurrent
- **Network tools**: Up to 3 concurrent

### Memory Management

```bash
# Monitor memory usage
winremote-mcp --debug  # Shows detailed memory stats

# Reduce memory for large screenshots
# Request max_width parameter: "Take a screenshot with max width 1920"
```

## Troubleshooting

### Connection Issues

```bash
# Test local connection
curl http://localhost:8090/health

# Test remote connection  
curl http://192.168.1.100:8090/health

# Test with authentication
curl -H "Authorization: Bearer your-key" http://192.168.1.100:8090/health
```

### Common Problems

| Problem | Solution |
|---------|----------|
| `Server not responding` | Check if port 8090 is blocked by firewall |
| `Authentication failed` | Verify `Authorization: Bearer <key>` header |
| `Screenshot is black` | Ensure Windows is unlocked and display active |
| `Permission denied` | Run as Administrator for registry/service operations |
| `OCR not working` | Install Tesseract: `winget install UB-Mannheim.TesseractOCR` |

### Debug Mode

```bash
# Enable detailed logging
winremote-mcp --debug

# Check logs for errors
winremote-mcp --debug 2>&1 | tee winremote.log
```

## Integration Examples

See our ready-to-use configurations:

- **[Claude Desktop](https://github.com/dddabtc/winremote-mcp/tree/master/skill/claude)**: Complete setup guide
- **[OpenClaw](https://github.com/dddabtc/winremote-mcp/tree/master/skill/openclaw)**: Full skill package  
- **[Cursor](https://github.com/dddabtc/winremote-mcp/tree/master/skill/cursor)**: `.cursor/mcp.json` config
