"""Dependency-free MCP server over stdio (newline-delimited JSON-RPC 2.0).

Implements the MCP lifecycle (``initialize``, ``notifications/initialized``,
``ping``) and the tools capability (``tools/list``, ``tools/call``) per the
2025-06-18 specification, with fallbacks for 2025-03-26 and 2024-11-05.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple

from . import __version__
from .config import Config
from .service import MAX_COMMAND_CHARS, MAX_WAIT_SECONDS, VMCommandService

LOG = logging.getLogger("vm_command_mcp.server")

SERVER_NAME = "vm-command-mcp"
LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_INSTRUCTIONS = (
    "Controls one configured VirtualBox VM. Use vm_status to inspect it, "
    "vm_start to boot it headless, vm_exec to run shell commands inside the "
    "guest OS through VirtualBox Guest Control, and vm_stop to shut it down. "
    "Commands execute only inside the guest, never on the host; there are no "
    "screenshot, mouse, or keyboard tools."
)


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def error_response(request_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def build_tool_definitions(config: Config) -> List[Dict[str, Any]]:
    """Tool metadata advertised by ``tools/list``."""
    return [
        {
            "name": "vm_status",
            "title": "VirtualBox VM status",
            "description": (
                "Return the configured VirtualBox VM's current state (for example "
                "poweroff, running, paused, saved) without changing anything. Read-only."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        },
        {
            "name": "vm_start",
            "title": "Start the VM headless",
            "description": (
                "Start the configured VirtualBox VM headless (`VBoxManage startvm "
                "<vm> --type headless`); a paused VM is resumed instead. If the VM "
                "is already running this returns immediately with already_running=true. "
                "When wait_seconds > 0 (default %d), wait until Guest Control can run a "
                "trivial command inside the guest so a following vm_exec works; the "
                "result then reports guest_ready. Requires VirtualBox Guest Additions "
                "and guest credentials configured on the host (never passed as tool "
                "arguments)." % config.start_wait_seconds
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": MAX_WAIT_SECONDS,
                        "default": config.start_wait_seconds,
                        "description": (
                            "Maximum time to wait for Guest Control readiness after "
                            "the VM starts. 0 starts the VM without waiting for the "
                            "guest OS to boot."
                        ),
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        },
        {
            "name": "vm_exec",
            "title": "Run a command in the guest VM",
            "description": (
                "Run a shell command inside the guest operating system through "
                "VirtualBox Guest Control. The command never runs on the host. "
                "Windows guests use `C:\\Windows\\System32\\cmd.exe /d /s /c <command>`; "
                "Linux guests use `/bin/sh -c <command>`. stdout and stderr are "
                "captured separately and each is truncated to %d characters. If the "
                "command runs longer than timeout_seconds, Guest Control terminates "
                "the guest process and timed_out is true. exit_code is the guest exit "
                "code when it is 0-93; it is null when VBoxManage collapses guest "
                "codes 94 and above to 126 (see exit_code_note). A non-zero exit_code "
                "is still ok=true because the command ran; ok=false means it could "
                "not be run, timed out, or the harness failed."
                % config.max_output_chars
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_COMMAND_CHARS,
                        "description": (
                            "Shell command text to execute inside the guest OS "
                            "(cmd.exe syntax on Windows guests, POSIX sh on Linux)."
                        ),
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": config.max_timeout_seconds,
                        "default": config.default_timeout_seconds,
                        "description": (
                            "Maximum guest run time in seconds before Guest Control "
                            "terminates the process."
                        ),
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
        },
        {
            "name": "vm_stop",
            "title": "Shut down the VM",
            "description": (
                "Shut down the configured VM. By default (`force=false`) this sends "
                "an ACPI power-button request (graceful) and waits up to wait_seconds "
                "for the VM to reach a stopped state (poweroff, saved or aborted). "
                "With force=true it powers the VM off immediately (like pulling the "
                "plug; unsaved guest data may be lost). If the VM is already stopped "
                "this returns already_stopped=true. If the wait expires, ok=false and "
                "the VM is still running; call again with force=true if appropriate."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Power off immediately instead of requesting a graceful "
                            "ACPI shutdown."
                        ),
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_WAIT_SECONDS,
                        "default": config.stop_wait_seconds,
                        "description": "Maximum time to wait for the VM to stop.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        },
    ]


def _validate_object(
    arguments: Dict[str, Any],
    specs: Dict[str, Tuple[Any, ...]],
    required: Tuple[str, ...] = (),
) -> List[str]:
    errors: List[str] = []
    for name in required:
        if name not in arguments:
            errors.append("missing required property '%s'" % name)
    for name in sorted(arguments):
        if name not in specs:
            errors.append("unexpected property '%s'" % name)
    for name, value in arguments.items():
        if name not in specs:
            continue
        spec = specs[name]
        kind = spec[0]
        if kind == "string":
            if not isinstance(value, str):
                errors.append("'%s' must be a string" % name)
                continue
            _, min_len, max_len = spec
            if len(value) < min_len:
                errors.append("'%s' must be at least %d character(s)" % (name, min_len))
            if len(value) > max_len:
                errors.append("'%s' must be at most %d characters" % (name, max_len))
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append("'%s' must be an integer" % name)
                continue
            _, minimum, maximum = spec
            if value < minimum or value > maximum:
                errors.append(
                    "'%s' must be between %d and %d" % (name, minimum, maximum)
                )
        elif kind == "boolean":
            if not isinstance(value, bool):
                errors.append("'%s' must be a boolean" % name)
    return errors


def validate_tool_arguments(
    tool_name: str, arguments: Any, config: Config
) -> List[str]:
    if not isinstance(arguments, dict):
        return ["arguments must be a JSON object"]
    if tool_name == "vm_status":
        return _validate_object(arguments, {})
    if tool_name == "vm_start":
        return _validate_object(
            arguments, {"wait_seconds": ("integer", 0, MAX_WAIT_SECONDS)}
        )
    if tool_name == "vm_stop":
        return _validate_object(
            arguments,
            {
                "force": ("boolean",),
                "wait_seconds": ("integer", 1, MAX_WAIT_SECONDS),
            },
        )
    if tool_name == "vm_exec":
        errors = _validate_object(
            arguments,
            {
                "command": ("string", 1, MAX_COMMAND_CHARS),
                "timeout_seconds": (
                    "integer",
                    1,
                    config.max_timeout_seconds,
                ),
            },
            required=("command",),
        )
        command = arguments.get("command")
        if isinstance(command, str):
            if not command.strip():
                errors.append("'command' must not be blank")
            if "\x00" in command:
                errors.append("'command' must not contain NUL characters")
        return errors
    return ["unknown tool"]


class MCPServer:
    """Routes decoded JSON-RPC messages to the VM service."""

    def __init__(self, service: VMCommandService, config: Config) -> None:
        self._service = service
        self._config = config
        self._tools: Dict[str, Dict[str, Any]] = {
            tool["name"]: tool for tool in build_tool_definitions(config)
        }
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "vm_status": lambda arguments: self._service.status(),
            "vm_start": lambda arguments: self._service.start(
                wait_seconds=arguments.get("wait_seconds")
            ),
            "vm_exec": lambda arguments: self._service.exec_command(
                arguments.get("command"), timeout_seconds=arguments.get("timeout_seconds")
            ),
            "vm_stop": lambda arguments: self._service.stop(
                force=arguments.get("force", False),
                wait_seconds=arguments.get("wait_seconds"),
            ),
        }
        self._initialized = False

    # ------------------------------------------------------------------ messages

    def handle_message(self, message: Any) -> Optional[Dict[str, Any]]:
        """Handle one decoded JSON-RPC message; returns a response or None."""
        if isinstance(message, list):
            return error_response(
                None,
                INVALID_REQUEST,
                "Invalid Request: JSON-RPC batching is not supported.",
            )
        if not isinstance(message, dict):
            return error_response(
                None, INVALID_REQUEST, "Invalid Request: expected a JSON object."
            )

        has_id = "id" in message
        request_id = message.get("id")
        method = message.get("method")
        valid_envelope = (
            message.get("jsonrpc") == "2.0"
            and isinstance(method, str)
            and bool(method)
        )

        if not has_id:
            # Notification: never reply. Only notifications/initialized matters.
            if valid_envelope and method == "notifications/initialized":
                self._initialized = True
            elif valid_envelope and method == "notifications/cancelled":
                LOG.debug("Client cancelled request %r", (message.get("params") or {}).get("requestId"))
            return None

        if not valid_envelope:
            return error_response(
                request_id,
                INVALID_REQUEST,
                "Invalid Request: jsonrpc must be '2.0' and method must be a non-empty string.",
            )

        try:
            result = self._dispatch(method, message.get("params"))
        except JsonRpcError as exc:
            return error_response(request_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - defensive
            LOG.exception("Unhandled error while processing %s", method)
            return error_response(request_id, INTERNAL_ERROR, "Internal error: %s" % exc)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: Any) -> Dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            raise JsonRpcError(INVALID_PARAMS, "Invalid params: expected an object.")

        if method == "initialize":
            p = params or {}
            requested = p.get("protocolVersion")
            version = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
            )
            LOG.info("initialize: requested %r, negotiated %r", requested, version)
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": _INSTRUCTIONS,
            }

        if method == "ping":
            return {}

        if method == "tools/list":
            return {"tools": [self._tools[name] for name in ("vm_status", "vm_start", "vm_exec", "vm_stop")]}

        if method == "tools/call":
            if params is None:
                raise JsonRpcError(
                    INVALID_PARAMS, "Invalid params: expected an object with 'name'."
                )
            name = params.get("name")
            if not isinstance(name, str) or name not in self._tools:
                raise JsonRpcError(INVALID_PARAMS, "Unknown tool: %s" % (name,))

            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise JsonRpcError(
                    INVALID_PARAMS,
                    "Invalid arguments for tool '%s': arguments must be an object." % name,
                )
            errors = validate_tool_arguments(name, arguments, self._config)
            if errors:
                raise JsonRpcError(
                    INVALID_PARAMS,
                    "Invalid arguments for tool '%s': %s" % (name, "; ".join(errors)),
                )

            handler = self._handlers[name]
            try:
                payload = handler(arguments)
            except Exception as exc:
                LOG.exception("Tool %s raised an unexpected exception", name)
                payload = {
                    "ok": False,
                    "error": "Internal error in tool '%s': %s" % (name, exc),
                }
            if not isinstance(payload, dict):
                payload = {
                    "ok": False,
                    "error": "Internal error: tool '%s' returned a non-object result." % name,
                }
            return {
                "content": [
                    {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}
                ],
                "structuredContent": payload,
                "isError": not bool(payload.get("ok")),
            }

        raise JsonRpcError(METHOD_NOT_FOUND, "Method not found: %s" % method)


def write_message(stream: BinaryIO, message: Dict[str, Any]) -> None:
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    stream.write(data)
    stream.flush()


def serve_stdio(server: MCPServer, stdin: BinaryIO, stdout: BinaryIO) -> int:
    """Serve newline-delimited JSON-RPC from binary stdin/stdout until EOF."""
    for raw_line in stdin:
        if not raw_line.strip():
            continue
        reply: Optional[Dict[str, Any]]
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            reply = error_response(None, PARSE_ERROR, "Parse error: message is not valid UTF-8.")
        else:
            try:
                message = json.loads(text)
            except json.JSONDecodeError as exc:
                reply = error_response(None, PARSE_ERROR, "Parse error: %s" % exc.msg)
            else:
                reply = server.handle_message(message)
        if reply is None:
            continue
        try:
            write_message(stdout, reply)
        except (BrokenPipeError, OSError):
            return 0
    return 0
