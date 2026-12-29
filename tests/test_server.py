from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

from vm_command_mcp import __version__
from vm_command_mcp.server import (
    LATEST_PROTOCOL_VERSION,
    MCPServer,
    serve_stdio,
)
from vm_command_mcp.service import MAX_COMMAND_CHARS
from tests.fakes import TEST_PASSWORD, make_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT_ROOT / "run_server.py"


class StubService:
    def __init__(self) -> None:
        self.calls = []
        self.responses: Dict[str, Any] = {
            "status": {"ok": True, "vm": "test-vm", "name": "Test VM", "state": "running", "running": True},
            "start": {"ok": True, "state": "running", "running": True, "guest_ready": True},
            "exec_command": {
                "ok": True,
                "exit_code": 0,
                "timed_out": False,
                "stdout": "hi\n",
                "stderr": "",
            },
            "stop": {"ok": True, "stopped": True, "running": False, "state": "poweroff"},
        }
        self.raise_for = set()

    def _get(self, name: str) -> Dict[str, Any]:
        if name in self.raise_for:
            raise RuntimeError("boom")
        return self.responses[name]

    def status(self) -> Dict[str, Any]:
        self.calls.append(("status", {}))
        return self._get("status")

    def start(self, wait_seconds=None) -> Dict[str, Any]:
        self.calls.append(("start", {"wait_seconds": wait_seconds}))
        return self._get("start")

    def exec_command(self, command, timeout_seconds=None) -> Dict[str, Any]:
        self.calls.append(("exec_command", {"command": command, "timeout_seconds": timeout_seconds}))
        return self._get("exec_command")

    def stop(self, force=False, wait_seconds=None) -> Dict[str, Any]:
        self.calls.append(("stop", {"force": force, "wait_seconds": wait_seconds}))
        return self._get("stop")


def request(method: str, params: Any = None, request_id: Any = 1) -> Dict[str, Any]:
    message: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class ProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config(max_timeout_seconds=321, default_timeout_seconds=45, start_wait_seconds=17, stop_wait_seconds=23)
        self.service = StubService()
        self.server = MCPServer(self.service, self.config)  # type: ignore[arg-type]

    def rpc(self, method: str, params: Any = None, request_id: Any = 1) -> Dict[str, Any]:
        response = self.server.handle_message(request(method, params, request_id))
        self.assertIsNotNone(response)
        return response  # type: ignore[return-value]

    # ------------------------------------------------------------------ lifecycle

    def test_initialize_handshake(self) -> None:
        response = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "unit-test", "version": "1.0"},
            },
        )
        result = response["result"]
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"]["tools"]["listChanged"], False)
        self.assertEqual(result["serverInfo"], {"name": "vm-command-mcp", "version": __version__})
        self.assertIn("instructions", result)
        self.assertIn("never on the host", result["instructions"])

    def test_initialize_negotiates_protocol_version(self) -> None:
        for requested in ("2025-03-26", "2024-11-05"):
            response = self.rpc("initialize", {"protocolVersion": requested})
            self.assertEqual(response["result"]["protocolVersion"], requested)
        response = self.rpc("initialize", {"protocolVersion": "2099-01-01"})
        self.assertEqual(response["result"]["protocolVersion"], LATEST_PROTOCOL_VERSION)
        response = self.rpc("initialize", {})
        self.assertEqual(response["result"]["protocolVersion"], LATEST_PROTOCOL_VERSION)

    def test_notifications_get_no_reply(self) -> None:
        self.assertIsNone(
            self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        self.assertIsNone(
            self.server.handle_message(
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}}
            )
        )
        self.assertIsNone(
            self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/whatever"})
        )
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "ping"}))
        self.assertIsNone(self.server.handle_message({"jsonrpc": "1.0", "method": "ping"}))

    def test_ping(self) -> None:
        response = self.rpc("ping", request_id="abc")
        self.assertEqual(response, {"jsonrpc": "2.0", "id": "abc", "result": {}})

    # ------------------------------------------------------------------ tools/list

    def test_tools_list_schema(self) -> None:
        tools = self.rpc("tools/list")["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(names, ["vm_status", "vm_start", "vm_exec", "vm_stop"])
        by_name = {tool["name"]: tool for tool in tools}
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)
            self.assertTrue(tool["description"])

        self.assertEqual(by_name["vm_status"]["inputSchema"]["properties"], {})
        self.assertTrue(by_name["vm_status"]["annotations"]["readOnlyHint"])

        start_props = by_name["vm_start"]["inputSchema"]["properties"]
        self.assertEqual(start_props["wait_seconds"]["minimum"], 0)
        self.assertEqual(start_props["wait_seconds"]["maximum"], 600)
        self.assertEqual(start_props["wait_seconds"]["default"], 17)

        exec_tool = by_name["vm_exec"]
        self.assertEqual(exec_tool["inputSchema"]["required"], ["command"])
        exec_props = exec_tool["inputSchema"]["properties"]
        self.assertEqual(exec_props["command"]["maxLength"], MAX_COMMAND_CHARS)
        self.assertEqual(exec_props["timeout_seconds"]["minimum"], 1)
        self.assertEqual(exec_props["timeout_seconds"]["maximum"], 321)
        self.assertEqual(exec_props["timeout_seconds"]["default"], 45)
        self.assertIn("Guest Control", exec_tool["description"])
        self.assertIn("never runs on the host", exec_tool["description"])

        stop_props = by_name["vm_stop"]["inputSchema"]["properties"]
        self.assertEqual(stop_props["force"]["type"], "boolean")
        self.assertFalse(stop_props["force"]["default"])
        self.assertEqual(stop_props["wait_seconds"]["default"], 23)
        self.assertEqual(stop_props["wait_seconds"]["minimum"], 1)

        serialized = json.dumps(tools)
        self.assertNotIn(TEST_PASSWORD, serialized)
        self.assertNotIn("guest_password", serialized)

    # ------------------------------------------------------------------ tools/call

    def test_call_vm_status(self) -> None:
        response = self.rpc("tools/call", {"name": "vm_status", "arguments": {}})
        result = response["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], self.service.responses["status"])
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), self.service.responses["status"])
        self.assertEqual(self.service.calls, [("status", {})])

    def test_call_vm_status_without_arguments_field(self) -> None:
        result = self.rpc("tools/call", {"name": "vm_status"})["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(self.service.calls, [("status", {})])

    def test_call_vm_exec_forwards_arguments(self) -> None:
        result = self.rpc(
            "tools/call",
            {"name": "vm_exec", "arguments": {"command": "echo hi", "timeout_seconds": 12}},
        )["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(
            self.service.calls, [("exec_command", {"command": "echo hi", "timeout_seconds": 12})]
        )
        self.assertEqual(result["structuredContent"]["stdout"], "hi\n")

    def test_call_vm_start_and_vm_stop(self) -> None:
        self.rpc("tools/call", {"name": "vm_start", "arguments": {}})
        self.rpc("tools/call", {"name": "vm_start", "arguments": {"wait_seconds": 0}})
        self.rpc("tools/call", {"name": "vm_stop", "arguments": {}})
        self.rpc("tools/call", {"name": "vm_stop", "arguments": {"force": True, "wait_seconds": 5}})
        self.assertEqual(
            self.service.calls,
            [
                ("start", {"wait_seconds": None}),
                ("start", {"wait_seconds": 0}),
                ("stop", {"force": False, "wait_seconds": None}),
                ("stop", {"force": True, "wait_seconds": 5}),
            ],
        )

    def test_tool_failure_sets_is_error_true(self) -> None:
        failure = {"ok": False, "error": "VM is not running", "exit_code": None, "timed_out": False}
        self.service.responses["exec_command"] = failure
        result = self.rpc(
            "tools/call", {"name": "vm_exec", "arguments": {"command": "dir"}}
        )["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"], failure)
        self.assertEqual(json.loads(result["content"][0]["text"]), failure)

    def test_guest_nonzero_exit_is_not_a_tool_error(self) -> None:
        self.service.responses["exec_command"] = {
            "ok": True,
            "exit_code": 3,
            "timed_out": False,
            "stdout": "",
            "stderr": "bad command\n",
        }
        result = self.rpc(
            "tools/call", {"name": "vm_exec", "arguments": {"command": "bad"}}
        )["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["exit_code"], 3)

    def test_handler_exception_becomes_tool_error_and_server_survives(self) -> None:
        self.service.raise_for.add("status")
        with self.assertLogs("vm_command_mcp.server", level="ERROR"):
            result = self.rpc("tools/call", {"name": "vm_status", "arguments": {}})["result"]
        self.assertTrue(result["isError"])
        self.assertFalse(result["structuredContent"]["ok"])
        self.assertIn("Internal error in tool 'vm_status': boom", result["structuredContent"]["error"])
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_non_object_handler_result_becomes_tool_error(self) -> None:
        self.service.responses["status"] = "oops"
        result = self.rpc("tools/call", {"name": "vm_status", "arguments": {}})["result"]
        self.assertTrue(result["isError"])
        self.assertIn("non-object result", result["structuredContent"]["error"])

    # ------------------------------------------------------------------ protocol errors

    def test_unknown_tool(self) -> None:
        response = self.rpc("tools/call", {"name": "nope", "arguments": {}})
        self.assertNotIn("result", response)
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(response["error"]["message"], "Unknown tool: nope")
        self.assertEqual(self.service.calls, [])

    def test_invalid_tool_arguments(self) -> None:
        cases = [
            ("vm_exec", {}, "command"),
            ("vm_exec", {"command": ""}, "command"),
            ("vm_exec", {"command": "   "}, "must not be blank"),
            ("vm_exec", {"command": 5}, "must be a string"),
            ("vm_exec", {"command": "x" * (MAX_COMMAND_CHARS + 1)}, "at most"),
            ("vm_exec", {"command": "x\x00y"}, "NUL"),
            ("vm_exec", {"command": "x", "timeout_seconds": 0}, "between 1 and 321"),
            ("vm_exec", {"command": "x", "timeout_seconds": 322}, "between 1 and 321"),
            ("vm_exec", {"command": "x", "timeout_seconds": 5.5}, "must be an integer"),
            ("vm_exec", {"command": "x", "timeout_seconds": True}, "must be an integer"),
            ("vm_exec", {"command": "x", "timeout_seconds": "5"}, "must be an integer"),
            ("vm_exec", {"command": "x", "extra": 1}, "unexpected property 'extra'"),
            ("vm_status", {"x": 1}, "unexpected property 'x'"),
            ("vm_start", {"wait_seconds": -1}, "between 0 and 600"),
            ("vm_start", {"wait_seconds": 601}, "between 0 and 600"),
            ("vm_start", {"wait_seconds": "10"}, "must be an integer"),
            ("vm_stop", {"force": "yes"}, "must be a boolean"),
            ("vm_stop", {"wait_seconds": 0}, "between 1 and 600"),
        ]
        for name, arguments, expected in cases:
            response = self.rpc("tools/call", {"name": name, "arguments": arguments})
            self.assertIn("error", response, (name, arguments))
            self.assertEqual(response["error"]["code"], -32602, (name, arguments))
            self.assertIn("Invalid arguments for tool '%s'" % name, response["error"]["message"])
            self.assertIn(expected, response["error"]["message"], (name, arguments))
        self.assertEqual(self.service.calls, [])

    def test_invalid_tool_call_params(self) -> None:
        for params in (
            None,
            [],
            "vm_status",
            {"arguments": {}},
            {"name": 5, "arguments": {}},
            {"name": "vm_status", "arguments": []},
            {"name": "vm_status", "arguments": "x"},
        ):
            response = self.rpc("tools/call", params)
            self.assertEqual(response["error"]["code"], -32602, params)
        self.assertEqual(self.service.calls, [])

    def test_unknown_method(self) -> None:
        response = self.rpc("resources/list")
        self.assertEqual(response["error"]["code"], -32601)
        self.assertIn("Method not found: resources/list", response["error"]["message"])

    def test_invalid_requests(self) -> None:
        cases = [
            ([request("ping")], None, -32600),
            ("hello", None, -32600),
            (42, None, -32600),
            ({"jsonrpc": "1.0", "id": 4, "method": "ping"}, 4, -32600),
            ({"jsonrpc": "2.0", "id": 5}, 5, -32600),
            ({"jsonrpc": "2.0", "id": 6, "method": ""}, 6, -32600),
            ({"jsonrpc": "2.0", "id": 7, "method": 9}, 7, -32600),
        ]
        for message, expected_id, code in cases:
            response = self.server.handle_message(message)
            self.assertIsNotNone(response, message)
            self.assertEqual(response["error"]["code"], code, message)
            self.assertEqual(response["id"], expected_id, message)


class StdioFramingTests(unittest.TestCase):
    def test_serve_stdio_mixed_input(self) -> None:
        config = make_config()
        service = StubService()
        server = MCPServer(service, config)  # type: ignore[arg-type]
        lines = [
            json.dumps(request("initialize", {"protocolVersion": "2025-06-18"}, 1)).encode(),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            b"",
            b"   ",
            b"not json at all",
            b"\xff\xfe\x00",
            json.dumps(request("ping", None, "two")).encode(),
            json.dumps(request("nope", None, 3)).encode(),
            json.dumps(request("tools/call", {"name": "vm_status", "arguments": {}}, 4)).encode(),
            json.dumps([request("ping", None, 9)]).encode(),
        ]
        stdin = io.BytesIO(b"\n".join(lines) + b"\n")
        stdout = io.BytesIO()
        rc = serve_stdio(server, stdin, stdout)
        self.assertEqual(rc, 0)

        raw = stdout.getvalue()
        self.assertTrue(raw.endswith(b"\n"))
        messages = [json.loads(line.decode("utf-8")) for line in raw.splitlines()]
        self.assertEqual([m["id"] for m in messages], [1, None, None, "two", 3, 4, None])
        self.assertIn("result", messages[0])
        self.assertEqual(messages[1]["error"]["code"], -32700)
        self.assertEqual(messages[2]["error"]["code"], -32700)
        self.assertEqual(messages[3]["result"], {})
        self.assertEqual(messages[4]["error"]["code"], -32601)
        self.assertFalse(messages[5]["result"]["isError"])
        self.assertEqual(messages[6]["error"]["code"], -32600)
        for message in messages:
            self.assertEqual(message["jsonrpc"], "2.0")
        self.assertEqual(service.calls, [("status", {})])

    def test_serve_stdio_survives_parse_error_then_works(self) -> None:
        config = make_config()
        service = StubService()
        server = MCPServer(service, config)  # type: ignore[arg-type]
        stdin = io.BytesIO(b"{broken\n" + json.dumps(request("ping", None, 2)).encode() + b"\n")
        stdout = io.BytesIO()
        self.assertEqual(serve_stdio(server, stdin, stdout), 0)
        messages = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(messages[0]["error"]["code"], -32700)
        self.assertEqual(messages[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_serve_stdio_returns_on_broken_pipe(self) -> None:
        class BrokenWriter:
            def write(self, data):
                raise BrokenPipeError()

            def flush(self):
                pass

        config = make_config()
        server = MCPServer(StubService(), config)  # type: ignore[arg-type]
        stdin = io.BytesIO(json.dumps(request("ping", None, 1)).encode() + b"\n")
        self.assertEqual(serve_stdio(server, stdin, BrokenWriter()), 0)


class SubprocessSmokeTests(unittest.TestCase):
    """Launches the real server process over pipes; no VirtualBox needed."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.secret = "smoke-test-secret-pw"
        self.env_name = "VM_CMD_MCP_SMOKE_TEST_PW"
        self.config_path = self.tmp / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "vm": "NoSuchVm",
                    "guest_os": "windows",
                    "guest_username": "SmokeUser",
                    "guest_password_env": self.env_name,
                    "vboxmanage_path": str(self.tmp / "missing-dir" / "VBoxManage.exe"),
                    "start_wait_seconds": 5,
                    "stop_wait_seconds": 5,
                }
            ),
            encoding="utf-8",
        )
        self.env = os.environ.copy()
        self.env[self.env_name] = self.secret

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, args, stdin_bytes: bytes = b""):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(LAUNCHER)] + args,
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=str(self.tmp),
            timeout=60,
        )

    def test_server_stdio_round_trip(self) -> None:
        messages = [
            request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}, 1),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request("ping", None, 2),
            request("tools/list", None, 3),
            request("tools/call", {"name": "vm_exec", "arguments": {"command": "echo hi", "timeout_seconds": 5}}, 4),
            request("tools/call", {"name": "vm_status", "arguments": {}}, 5),
            request("tools/call", {"name": "nope", "arguments": {}}, 6),
        ]
        payload = b"".join(json.dumps(m).encode("utf-8") + b"\n" for m in messages)
        proc = self._run(["serve", "--config", str(self.config_path)], payload)
        stdout = proc.stdout.decode("utf-8")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, stderr)
        responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6])

        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(responses[1]["result"], {})
        self.assertEqual(
            [tool["name"] for tool in responses[2]["result"]["tools"]],
            ["vm_status", "vm_start", "vm_exec", "vm_stop"],
        )
        for index in (3, 4):
            result = responses[index]["result"]
            self.assertTrue(result["isError"], result)
            self.assertFalse(result["structuredContent"]["ok"])
            self.assertIn("Executable not found", result["structuredContent"]["error"])
        self.assertEqual(responses[5]["error"]["code"], -32602)
        self.assertIn("Unknown tool: nope", responses[5]["error"]["message"])
        self.assertNotIn(self.secret, stdout)
        self.assertNotIn(self.secret, stderr)

    def test_doctor_reports_without_leaking_password(self) -> None:
        proc = self._run(["doctor", "--config", str(self.config_path)])
        stdout = proc.stdout.decode("utf-8")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 1, stderr)
        report = json.loads(stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(report["password"]["configured"])
        self.assertIn(self.env_name, report["password"]["source"])
        self.assertFalse(report["vboxmanage"]["ok"])
        self.assertIn("Executable not found", report["vboxmanage"]["error"])
        self.assertNotIn(self.secret, stdout)
        self.assertNotIn(self.secret, stderr)

    def test_serve_with_missing_config_exits_nonzero_without_stdout(self) -> None:
        proc = self._run(["serve", "--config", str(self.tmp / "does-not-exist.json")])
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"configuration error", proc.stderr)


if __name__ == "__main__":
    unittest.main()
