# vm-command-mcp

A small, dependency-free MCP server that lets an AI model run shell commands **inside one VirtualBox guest VM** and read back their exit code, stdout, and stderr.

It is command-only by design:

- No screenshots, computer vision, mouse, or keyboard automation.
- Commands are executed in the guest by `VBoxManage guestcontrol <vm> run`.
- The host shell is never invoked with model-supplied text.
- The server is bound to one configured VM name or UUID and exposes only four tools.

This project is independent of any GUI-automation harness.

## Requirements

- Python 3.9 or newer.
- VirtualBox installed on the host with `VBoxManage` (Windows Home is fine; VirtualBox is used instead of Windows Sandbox). Developed and checked against VirtualBox 6.1.26; VirtualBox 7.x uses the same Guest Control command shape but was not run here.
- A VirtualBox VM that has VirtualBox **Guest Additions** installed and running inside the guest.
- A guest OS user name and password that Guest Control can log in with.
- The VM must be able to boot headless and reach the login screen unattended.

Guest systems supported:

| `guest_os` | Guest shell invoked by `vm_exec` |
| --- | --- |
| `windows` | `C:\Windows\System32\cmd.exe /d /s /c <command>` |
| `linux` | `/bin/sh -c <command>` |

## Files

```text
vm-command-mcp/
  vm_command_mcp/        Python package (config, VBoxManage wrapper, tools, MCP server, CLI)
  run_server.py          Launcher for MCP clients that cannot set a working directory
  config.example.json    Non-secret configuration template
  tests/                 Standard-library unittest suite with a fake VBoxManage
  pyproject.toml         Optional packaging / `vm-command-mcp` console script
```

## Quick start

1. Create a configuration file (for example `config.json`) from `config.example.json` and set at least `vm`, `guest_os`, `guest_username`, and `vboxmanage_path`. Local config files, password files, and `.env` files are ignored by `.gitignore`.

   ```json
   {
     "vm": "MyVM",
     "guest_os": "windows",
     "guest_username": "User",
     "guest_domain": null,
     "guest_password_env": "VM_COMMAND_MCP_GUEST_PASSWORD",
     "guest_password_file": null,
     "vboxmanage_path": "C:\\Program Files\\Oracle\\VirtualBox\\VBoxManage.exe",
     "default_timeout_seconds": 60,
     "max_timeout_seconds": 600,
     "start_wait_seconds": 90,
     "stop_wait_seconds": 45,
     "max_output_chars": 20000,
     "host_timeout_grace_seconds": 15,
     "output_encoding": "auto"
   }
   ```

2. Provide the guest password without putting it in the config file. Choose one:

   - Environment variable: set `VM_COMMAND_MCP_GUEST_PASSWORD` (or the name in `guest_password_env`).
   - Password file: set `"guest_password_file": "C:\\path\\to\\guest-password.txt"` and put the password on the first line. Relative paths are resolved against the config file's directory.
   - If both are present, the environment variable wins. To disable one source, set it to `null`.

   A password file or environment variable is read when a tool call needs it. The password is passed to `VBoxManage` over the child process's stdin (`--passwordfile stdin`), never on the command line, never in tool arguments, and never logged.

3. Run the read-only diagnostic. It checks the config, password availability, `VBoxManage --version`, and that the configured VM exists, without starting it:

   ```powershell
   C:\Users\you\AppData\Local\Programs\Python\Python39\python.exe run_server.py doctor --config C:\path\to\config.json
   ```

   `"ok": true` means config, password source, `VBoxManage`, and VM registration all checked out. Start the VM with `vm_start` before using `vm_exec`.

4. Register the server with an MCP client. The client starts one `serve` process and talks newline-delimited JSON-RPC 2.0 over stdin/stdout. Example entry using the launcher (adjust the paths):

   ```json
   {
     "mcpServers": {
       "vm-command": {
         "command": "C:\\Users\\you\\AppData\\Local\\Programs\\Python\\Python39\\python.exe",
         "args": [
           "C:\\path\\to\\vm-command-mcp\\run_server.py",
           "serve",
           "--config",
           "C:\\path\\to\\vm-command-mcp\\config.json"
         ],
         "env": {
           "VM_COMMAND_MCP_GUEST_PASSWORD": "<guest password>"
         }
       }
     }
   }
   ```

   If your client does not support an `env` map, use `guest_password_file` in the config instead. `serve --log-level DEBUG` logs to stderr only; stdout is reserved for MCP messages.

## Tools

| Tool | Arguments | Behavior |
| --- | --- | --- |
| `vm_status` | none | Read-only. Reports the VM's current state (`poweroff`, `running`, `paused`, `saved`, ...). |
| `vm_start` | `wait_seconds` (0-600, default from config) | Starts a powered-off/saved/aborted VM headless. Resumes a paused VM. If already running, returns immediately. With `wait_seconds > 0`, probes Guest Control with a trivial command until it can run, then reports `guest_ready`. |
| `vm_exec` | `command` (required), `timeout_seconds` (1 to `max_timeout_seconds`) | Runs the command through the guest shell via Guest Control and returns exit code, stdout, stderr, and timing. |
| `vm_stop` | `force` (bool, default `false`), `wait_seconds` (1-600) | Graceful shutdown sends an ACPI power-button request; `force=true` powers off immediately. Polls until the VM is stopped or the wait expires. Already-stopped VMs return `already_stopped`. |

### `vm_exec` result

```json
{
  "ok": true,
  "exit_code": 0,
  "timed_out": false,
  "stdout": "hello\r\n",
  "stderr": "",
  "stdout_truncated": false,
  "stderr_truncated": false,
  "stdout_chars": 7,
  "stderr_chars": 0,
  "duration_ms": 123,
  "timeout_seconds": 30,
  "exit_code_note": null,
  "error": null
}
```

- `ok: true` means the command was actually executed in the guest. A non-zero guest `exit_code` still has `ok: true`; inspect `exit_code` and `stderr`.
- `ok: false` means the command could not be run, timed out, or the harness/VM failed; `error` explains why and stdout/stderr captured so far are still returned.
- `stdout` and `stderr` are captured separately and each is truncated to `max_output_chars` characters (a truncation marker is appended; `*_truncated` and `*_chars` describe the full output).
- In the MCP response, `isError` mirrors `not ok`.

Guest exit codes are mapped from `VBoxManage`'s process exit code:

| `VBoxManage` exit code | Meaning in `vm_exec` |
| --- | --- |
| `0` | Guest exit code `0` |
| `33..125` | Guest exit code `rc - 32` (covers guest codes 1-93) |
| `126` | Guest code 94 or higher; exact code unavailable (`exit_code` is `null`, see `exit_code_note`) |
| `20` | Guest-side timeout; `timed_out: true` (Guest Control kills the guest process) |
| `16` | Guest process exited non-zero but the exact code was not reported |
| `17` | Guest process could not be started (check the shell path and Guest Additions) |
| `18` / `19` | Guest process terminated by a signal / abnormally |
| `21` | Guest Control session ended (VM or Guest Additions service stopped) |
| `22` | Guest command was cancelled |
| `1`, `2`, or other | Harness/VirtualBox failure; the cleaned error text is returned with hints when recognizable |

### Timeouts

`vm_exec` enforces a timeout in two places:

1. **Guest-side (primary):** `--timeout <ms>` is passed to Guest Control, which terminates the guest process when the limit expires.
2. **Host-side safety net:** the host waits at most `timeout_seconds + host_timeout_grace_seconds`; if `VBoxManage` still has not returned, the server sends a best-effort break, then kills the `VBoxManage` process. If that happens `timed_out` is `true` and the guest process may still be running.

## Configuration reference

| Key | Default | Notes |
| --- | --- | --- |
| `vm` | required | VM name or UUID exactly as VirtualBox knows it. |
| `guest_os` | required | `windows` or `linux` (aliases `win`, `win32`, `posix`, `unix` accepted). |
| `guest_username` | required | Guest account used by Guest Control. |
| `guest_domain` | `null` | Optional Windows domain passed as `--domain`. |
| `guest_password_env` | `VM_COMMAND_MCP_GUEST_PASSWORD` | Environment variable holding the password; `null` or `""` disables it. |
| `guest_password_file` | `null` | Host file whose first line is the password; relative to the config directory; `null` disables it. |
| `vboxmanage_path` | auto-detect | Path to `VBoxManage`/`VBoxManage.exe`; if omitted, searches `PATH` and standard VirtualBox install locations. |
| `default_timeout_seconds` | `60` | Timeout for `vm_exec` when `timeout_seconds` is omitted. |
| `max_timeout_seconds` | `600` | Upper bound for `vm_exec` `timeout_seconds`. |
| `start_wait_seconds` | `90` | Default `wait_seconds` for `vm_start`. |
| `stop_wait_seconds` | `45` | Default `wait_seconds` for `vm_stop`. |
| `max_output_chars` | `20000` | Per-stream output truncation limit (100-2,000,000). |
| `host_timeout_grace_seconds` | `15` | Extra host-side time beyond the guest timeout before killing `VBoxManage`. |
| `output_encoding` | `"auto"` | `"auto"` tries UTF-8 then the platform OEM/ANSI code page; or name any Python codec. |

Unknown config keys are rejected. Control characters in config values and in the password are rejected (VBoxManage's password reader stops at the first control character). Passwords longer than 511 bytes are rejected to match VBoxManage's input buffer.

## Security notes

- Model input never reaches a host shell. Only a fixed set of `VBoxManage` argv forms is executed (`--version`, `showvminfo`, `startvm`, `controlvm`, `guestcontrol run`), and `command` is passed only after `--` to `guestcontrol run`.
- The configured VM is the only VM the server operates on.
- Casting a guest command to the guest OS still runs with the guest user's privileges; treat shell commands from a model as code you chose to run inside that VM.
- The guest password is never included in tool results or logs and is masked out of captured output if it appears verbatim (secrets of 4+ characters).
- `config.json`, password files, `.env*`, and similar local files are listed in `.gitignore`; `config.example.json` contains no secrets. Review the ignore list before committing.
- `vm_stop` with `force=true` is equivalent to pulling the plug; unsaved guest work may be lost. Prefer the graceful default first.

## Limitations and practical notes

- Real command execution requires a running VM with Guest Additions and valid guest credentials; without them `vm_start` reports that Guest Control did not become ready and `vm_exec` returns an error with a hint.
- Only the interactive user session login path of Guest Control is used; no elevated guest privileges are requested.
- Guest stdout/stderr are buffered in host memory by `VBoxManage` before truncation; avoid commands that emit gigabytes of output.
- On Windows guests, the command is passed as a single argument to `cmd.exe /d /s /c`; quoting of complex commands follows VirtualBox Guest Control's Windows argument handling.
- Guest exit codes 94 and above are collapsed to `126` by `VBoxManage`, so the exact value is unavailable.
- `vm_start` waits for Guest Control readiness by running `exit 0` repeatedly; a VM that boots to a locked screen or with Guest Additions disabled will report `guest_ready: false`.
- No snapshot, shared-folder, file-transfer, or display/GUI tools are included.

## Development

Run the test suite (standard library only; uses a fake VBoxManage and never starts a VM):

```powershell
& C:\Users\you\AppData\Local\Programs\Python\Python39\python.exe -m unittest discover -s tests -t .
```

The suite covers config validation, password resolution and redaction, argv construction, subprocess timeout handling, exit-code mapping, VM start/stop state machines with a deterministic clock, MCP lifecycle and error handling, stdio framing, and a real subprocess smoke test of the server and `doctor` with a missing VBoxManage path.

Optional console script after `pip install -e .`:

```powershell
vm-command-mcp doctor --config C:\path\to\config.json
vm-command-mcp serve --config C:\path\to\config.json
```
