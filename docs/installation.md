# Installation Guide

## System Requirements

- **Operating System**: Windows 10 or Windows 11 (Windows 7 SP1 is possible via the [legacy deployment guide](#windows-7-legacy-deployment) below)
- **Python**: 3.10 or higher
- **Memory**: 100MB+ available RAM
- **Network**: Optional (for remote access)

## Quick Installation

### From PyPI (Recommended)

```bash
pip install winremote-mcp
```

This installs the core package with all essential dependencies.

### From Source

```bash
git clone https://github.com/dddabtc/winremote-mcp.git
cd winremote-mcp
pip install .
```

## Optional Dependencies

### OCR Support

For text extraction from screenshots:

```bash
# Install Tesseract OCR engine
winget install UB-Mannheim.TesseractOCR

# Install Python dependencies
pip install winremote-mcp[ocr]
```

Supported OCR languages include:
- **English**: `eng` (default)
- **Chinese**: `chi_sim` (Simplified), `chi_tra` (Traditional)
- **Japanese**: `jpn`
- **Korean**: `kor`
- **100+ more languages** available

### Development Dependencies

```bash
pip install winremote-mcp[test]
```

## Verification

Test your installation:

```bash
# Check version
winremote-mcp --version

# Start server (should show "Server running on...")
winremote-mcp

# Health check (in another terminal)
curl http://localhost:8090/health
```

Expected output: `{"status":"ok","version":"0.4.4"}`

## Troubleshooting

### Python Version Issues

**Problem**: `ERROR: Python 3.9 is not supported`

**Solution**: Upgrade to Python 3.10+:
```bash
# Check current version
python --version

# Install Python 3.11 (recommended)
winget install Python.Python.3.11
```

### Permission Errors

**Problem**: `Access denied` when accessing registry/services

**Solution**: Run as Administrator:
1. Right-click Command Prompt
2. Select "Run as administrator"
3. Run `winremote-mcp`

### Port Already in Use

**Problem**: `OSError: [Errno 10048] Only one usage of each socket address`

**Solution**: Use a different port:
```bash
winremote-mcp --port 8091
```

Or find what's using port 8090:
```bash
netstat -ano | findstr :8090
taskkill /PID <pid> /F
```

### OCR Installation Issues

**Problem**: `pytesseract.TesseractNotFoundError`

**Solutions**:

1. **Install Tesseract via Winget** (recommended):
   ```bash
   winget install UB-Mannheim.TesseractOCR
   ```

2. **Manual installation**:
   - Download from [GitHub releases](https://github.com/UB-Mannheim/tesseract/wiki)
   - Add to PATH: `C:\Program Files\Tesseract-OCR`

3. **Verify installation**:
   ```bash
   tesseract --version
   ```

### Import Errors

**Problem**: `ModuleNotFoundError: No module named 'win32api'`

**Solution**: Install Windows-specific dependencies:
```bash
pip install pywin32
```

### Firewall Warnings

**Problem**: Windows Defender firewall popup when starting server

**Solution**: 
1. Click "Allow access" for private networks
2. Or run with localhost-only (default behavior):
   ```bash
   winremote-mcp  # Only accessible from 127.0.0.1
   ```

## Next Steps

Once installed successfully:

1. **Configure MCP Client**: See [Usage Guide](usage.md) for Claude Desktop, OpenClaw, or Cursor setup
2. **Enable Remote Access**: Use `--host 0.0.0.0 --auth-key "your-key"` for network access
3. **Auto-Start**: Run `winremote-mcp install` to start on boot

## Advanced Installation

### Virtual Environment (Recommended)

```bash
# Create virtual environment
python -m venv winremote-env

# Activate (Windows)
winremote-env\Scripts\activate

# Install
pip install winremote-mcp
```

### Docker (Experimental)

!!! warning "Windows Container Limitations"
    Docker support requires Windows containers and has GUI limitations. Direct installation is recommended.

```dockerfile
# Dockerfile.windows
FROM mcr.microsoft.com/windows/servercore:ltsc2022
RUN pip install winremote-mcp
EXPOSE 8090
CMD ["winremote-mcp", "--host", "0.0.0.0"]
```

### Portable Installation

For USB/portable deployment:

```bash
# Install to specific directory
pip install --target ./winremote-portable winremote-mcp

# Run from portable directory
python -m winremote --transport stdio
```

### Windows 7 (Legacy Deployment)

Windows 7 is outside the supported platforms (see [System Requirements](#system-requirements)), but a fully working environment — including screen capture, OCR and remote access — can be deployed on Windows 7 SP1 with **Python 3.12** and pinned dependencies. The recipe below was verified in production on Windows 7 SP1 + PowerShell 2.0 + winremote-mcp 0.4.24.

#### Why dependencies must be pinned

Extension modules built with **Rust 1.78 or newer** (shipped by package maintainers after May 2024) do not load on Windows 7 — the process fails with *"Не найдена указанная процедура" / "The specified procedure could not be found"*. Several core dependencies therefore have to stay on the last pre-Rust-1.78 releases:

| Package | Pinned version | Reason |
|---|---|---|
| `fastmcp` | 2.8.1 | Last release that does not require `pydantic>=2.11` |
| `pydantic` | 2.7.1 | Pulls `pydantic-core==2.18.2` — last build before Rust 1.78 |
| `pydantic-settings` | 2.5.2 | Newer releases require `pydantic>=2.9` |
| `openapi-pydantic` | 0.5.1 | Newer releases require `pydantic>=2.9` |
| `authlib` | 1.6.1 | Newer releases require `cryptography>=45` |
| `cryptography` | 42.0.5 | February 2024 build, before Rust 1.78 |
| `Pillow` | 9.5.0 | Newer versions run but **screen capture fails** on Windows 7 |

The remaining runtime dependencies (`psutil`, `click`, `python-dotenv`, `thefuzz`, `tabulate`, `markdownify`, `python-multipart`, `idna`, `starlette`, `pyjwt`, `pyautogui`, `pywin32`) are pure Python or ship Windows 7-compatible wheels and can be installed unpinned.

#### Installation steps

**Step 1 — update the OS.** Before installing Python, bring Windows 7 SP1 up to date with [UpdatePack7R2](https://blog.simplix.info/update7/) (direct download: [update7.simplix.info/UpdatePack7R2.exe](https://update7.simplix.info/UpdatePack7R2.exe)). The pack installs all post-SP1 updates in one pass — including every KB Python needs on this platform (e.g. KB3063858) — works with any edition/language of Windows 7 SP1 and Server 2008 R2 SP1, and supports unattended installation (`UpdatePack7R2.exe /S` for fully silent, `/Silent` for passive with progress). A reboot is required after it finishes.

For offline installation — and for users in Russia/Belarus, where later releases of the pack restrict operation — an older self-contained build is sufficient: `UpdatePack7R2-22.2.10--ie11++.exe` (SHA256 `520f5691033cafeade6e781d321bcf94196d21608d3f45e862163d1bdb197954`). Unlike the current online downloader, it carries all updates (IE11 included) inside the single executable and needs no Internet access; the `++` filename suffix requests passive unattended installation.

**Step 2 — install Python.** Official Python installers refuse to run on Windows 7 starting with Python 3.9. Use the unofficial installers published at [adang1345/PythonVista](https://github.com/adang1345/PythonVista): grab the full offline installer from the [latest 3.12 release](https://github.com/adang1345/PythonVista/releases/tag/v3.12.16), e.g. `python-3.12.16-amd64-full.exe`. If you skipped the update pack above, note that Windows 7 SP1 must have update **KB3063858** (or the superseded KB2533623) installed for Python to run.

```bash
# Check interpreter (Python 3.12 from the unofficial installers above)
python --version

# Install the package WITHOUT dependencies: the package metadata
# requires fastmcp>=3.2, which conflicts with the pinned fastmcp 2.8.1
pip install winremote-mcp==0.4.24 --no-deps

# Critical pinned dependencies (see table above)
pip install fastmcp==2.8.1 pydantic==2.7.1 pydantic-settings==2.5.2 openapi-pydantic==0.5.1 authlib==1.6.1 cryptography==42.0.5 Pillow==9.5.0

# Remaining runtime dependencies
pip install psutil click python-dotenv "thefuzz[speedup]" tabulate markdownify python-multipart idna starlette pyjwt pyautogui pywin32
```

Keep a snapshot of the resulting environment (`pip freeze > win7-requirements.txt`) so the machine can be rebuilt without re-solving the pins.

#### Rules for this environment

- **Never run `pip install --upgrade`** (and never upgrade dependencies piecemeal): resolvers will pull Rust-1.78+ wheels that break the environment. To move to a newer winremote-mcp, re-verify every pin first.
- Upgrading `Pillow` past 9.5.0 silently breaks screen capture (`Snapshot`/OCR tooling) even though the package imports fine.
- When upgrading winremote-mcp itself, repeat the `--no-deps` install and re-check the pin table against the new `pyproject.toml` requirements.

#### Windows 7 platform caveats

- **`winget` is unavailable** — install Tesseract OCR manually from [GitHub releases](https://github.com/UB-Mannheim/tesseract/wiki) (5.3.4 verified, including Russian `rus.traineddata`), then `pip install pytesseract` and point `TESSERACT_CMD` to the binary.
- **PowerShell 2.0 limitations** (relevant for maintenance scripts and the `Shell` tool): no `&&` operator, no `Get-FileHash`, `Get-ScheduledTask`, `Get-NetTCPConnection` or `Get-Content -Raw`; `>` redirection writes UTF-16 LE (use `| Out-File -Encoding UTF8`); hash files with `certutil -hashfile <file> SHA256`.
- The Windows 7 console uses an OEM code page (e.g. CP866 on Russian systems). Set `PYTHONIOENCODING=utf-8` in the startup batch file so server stdio logs stay readable; note that this does not affect how the `Shell` tool decodes subprocess output.
- **Auto-start**: the stock `winremote-mcp install` command creates an `ONSTART` scheduled task. For interactive-session tools (screenshots, keyboard) prefer an `ONLOGON` task running a `start_mcp.bat` that sets `PYTHONIOENCODING=utf-8` before launching `python -m winremote`.

#### Verification

Verify exactly as in the [main verification section](#verification) — `winremote-mcp --version`, `winremote-mcp`, and the `/health` endpoint all work the same on Windows 7.
