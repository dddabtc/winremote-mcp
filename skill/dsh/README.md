# winremote-mcp for DeepSeek Harness (DSH)

Use winremote-mcp as a remote Windows control MCP server from DeepSeek Harness. Run the server on the Windows machine you want the agent to control, then connect it through a configuration-only MCP bundle.

## 1. Install and start winremote-mcp on Windows

```powershell
pip install winremote-mcp
winremote-mcp --host 0.0.0.0 --port 8090 --auth-key "your-secret-key"
```

For trusted local-only testing, you can omit `--host 0.0.0.0` and `--auth-key`, but remote access should use an auth key.

Optional auto-start on boot:

```powershell
winremote-mcp install
```

## 2. Connect the MCP server to DSH

DSH attaches MCP servers through the bundled `@deepseek-ai/dsh-mcp-client`. In your configuration-only bundle's `cordis.patch.yml`, insert the client:

`cordis.patch.yml` for a remote Windows machine (streamable-http):

```yaml
- insert:
    - id: winremote-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: winremote
        transport: streamable-http
        url: http://<windows-ip>:8090/mcp
        headers:
          Authorization: Bearer your-secret-key
        failOnStartupError: true
```

Use the same key you passed to `--auth-key` when starting the server.

After changing the configuration, restart DSH: it loads the MCP tools at startup, so make sure the winremote-mcp server is already running — if the MCP server is down when DSH starts, its tools will not be available.

## 3. Verify from DSH

The tools are exposed as `mcp__winremote__<tool>` (for example `mcp__winremote__Shell`). Ask the agent, for example:

> Take a screenshot of the Windows desktop and tell me what is visible.

or:

> Run `Get-ComputerInfo` on the Windows machine through winremote.

## Connection Recovery (MCP Server Restarts)

The problem is not transient network drops — the DSH reconnect logic handles those. The problem is the MCP session-id. Without the flags below, the first DSH connection to the server establishes a stateful MCP session, and DSH remembers its session-id. When the winremote-mcp server restarts (update, crash, machine reboot), that session no longer exists on the server, but DSH keeps addressing the dead session-id and considers the server lost: the tools disappear from the list and do not come back until DSH itself is restarted.

The fix is to run the server stateless so there is no session to lose. The startup script (`start_mcp.bat`) sets two FastMCP environment flags:

```bat
set FASTMCP_STATELESS_HTTP=true
set FASTMCP_JSON_RESPONSE=true
```

- `FASTMCP_STATELESS_HTTP=true` — the streamable-http transport processes each HTTP request independently, without server-side session state and without a long-lived SSE stream the client has to keep open.
- `FASTMCP_JSON_RESPONSE=true` — every POST is answered with a plain JSON body instead of switching to an SSE stream.

With both flags DSH never stores a session-id: the client-server dialogue is ordinary request/response traffic, a server restart does not invalidate anything, and the next request after the restart simply works. The first call issued while the server is still starting may fail with `fetch failed` — just retry it.

## Available capabilities

Once connected, the DSH agent can use winremote tools for:

- screenshots and annotated screenshots
- clicking, typing, scrolling, and window focus
- PowerShell/CMD execution
- file read/write/upload/download
- process, service, task, registry, and event log management
- OCR and short screen recordings

## File Operations

`FileUpload` and `FileDownload` load the transferred file into the DSH session itself — a large file does not just break the current dialogue or tool call: loading the session in DSH crashes with an out-of-memory error. Tell the agent explicitly: without a warning in the prompt or config, it will naturally reach for these tools when asked to move files. For big transfers use another channel instead — for example scp against an SSH server (sshd) running on the Windows machine:

```bash
scp local-file.zip user@<windows-ip>:C:/Users/user/Desktop/
scp user@<windows-ip>:C:/Users/user/report.txt ./
```

Even better, disable these tools on the server side by adding them to the exclude list in `winremote.toml` so the agent cannot pick them at all:

```toml
[tools]
exclude = ["FileUpload", "FileDownload"]
```

The remaining file tools (`FileRead`, `FileWrite`, `FileList`, `FileSearch`) stay available and are fine for small files.

## Links

- GitHub: https://github.com/dddabtc/winremote-mcp
- PyPI: https://pypi.org/project/winremote-mcp/
