from __future__ import annotations

import os
import sys
import time
import unittest

from vm_command_mcp.vbox import (
    VBoxError,
    VBoxManage,
    clean_vbox_stderr,
    parse_machinereadable,
)
from tests.fakes import FAKE_VBOX, FakeRunner, vm_info_text


def make_vbox(handler) -> tuple:
    runner = FakeRunner(handler)
    return VBoxManage(FAKE_VBOX, "test-vm", runner=runner), runner


class ParseTests(unittest.TestCase):
    def test_parse_machinereadable(self) -> None:
        data = parse_machinereadable(vm_info_text(state="poweroff"))
        self.assertEqual(data["name"], "Test VM")
        self.assertEqual(data["VMState"], "poweroff")
        self.assertEqual(data["ostype"], "Windows 10 (64-bit)")
        self.assertEqual(data["cpus"], "2")
        self.assertIn("VirtualBox VMs", data["CfgFile"])

    def test_parse_ignores_noise(self) -> None:
        self.assertEqual(parse_machinereadable("\nnot a pair\n\nkey=value\n"), {"key": "value"})

    def test_clean_vbox_stderr(self) -> None:
        raw = (
            "VBoxManage.exe: error: Machine \"x\" is not running (currently powered off)!\n"
            "VBoxManage.exe: error: Details: code VBOX_E_INVALID_VM_STATE (0x80bb0002), component SessionMachine\n"
            "VBoxManage.exe: error: Context: \"foo\" at line 42 of file bar.cpp\n"
        )
        cleaned = clean_vbox_stderr(raw)
        self.assertEqual(cleaned, 'Machine "x" is not running (currently powered off)!')

    def test_clean_vbox_stderr_keeps_unknown_lines(self) -> None:
        self.assertEqual(clean_vbox_stderr("plain failure\nsecond line"), "plain failure\nsecond line")
        self.assertEqual(clean_vbox_stderr(""), "")


class VBoxManageAdapterTests(unittest.TestCase):
    def test_version(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, runner = make_vbox(lambda call: CommandResult(0, "6.1.26r145957\n", "", False, 5))
        self.assertEqual(vbox.version(), "6.1.26r145957")
        self.assertEqual(runner.calls[0]["argv"], [FAKE_VBOX, "--version"])
        self.assertIsNone(runner.calls[0]["stdin_text"])

    def test_show_vm_info(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, runner = make_vbox(
            lambda call: CommandResult(0, vm_info_text(state="running"), "", False, 9)
        )
        info = vbox.show_vm_info()
        self.assertEqual(info.name, "Test VM")
        self.assertEqual(info.state, "running")
        self.assertEqual(info.ostype, "Windows 10 (64-bit)")
        self.assertEqual(info.uuid, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(
            runner.calls[0]["argv"],
            [FAKE_VBOX, "showvminfo", "test-vm", "--machinereadable"],
        )

    def test_show_vm_info_not_found(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        def handler(call):
            return CommandResult(
                1,
                "",
                "VBoxManage.exe: error: Could not find a registered machine named 'test-vm'\n"
                "VBoxManage.exe: error: Details: code VBOX_E_OBJECT_NOT_FOUND (0x80bb0001), component VirtualBoxWrap\n"
                "VBoxManage.exe: error: Context: \"FindMachine\" at line 1 of file x.cpp\n",
                False,
                4,
            )

        vbox, _ = make_vbox(handler)
        with self.assertRaises(VBoxError) as ctx:
            vbox.show_vm_info()
        message = str(ctx.exception)
        self.assertIn("was not found in VirtualBox", message)
        self.assertIn("Could not find a registered machine", message)
        self.assertNotIn("Details:", message)
        self.assertNotIn("Context:", message)

    def test_show_vm_info_timeout(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, _ = make_vbox(lambda call: CommandResult(1, "", "", True, 20000))
        with self.assertRaises(VBoxError) as ctx:
            vbox.show_vm_info()
        self.assertIn("Timed out", str(ctx.exception))

    def test_show_vm_info_unexpected_output(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, _ = make_vbox(lambda call: CommandResult(0, "garbage\n", "", False, 1))
        with self.assertRaises(VBoxError):
            vbox.show_vm_info()

    def test_guest_run_passes_password_only_on_stdin(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, runner = make_vbox(
            lambda call: CommandResult(0, "hello\n", "", False, 25)
        )
        result = vbox.guest_run(
            guest_executable=r"C:\Windows\System32\cmd.exe",
            guest_args=["/d", "/s", "/c", "echo hello"],
            username="User",
            password="p@ss word",
            domain=None,
            timeout_seconds=30,
            host_timeout_seconds=45.0,
        )
        self.assertEqual(result.stdout, "hello\n")
        call = runner.calls[0]
        self.assertEqual(
            call["argv"],
            [
                FAKE_VBOX,
                "guestcontrol",
                "test-vm",
                "run",
                "--exe",
                r"C:\Windows\System32\cmd.exe",
                "--username",
                "User",
                "--passwordfile",
                "stdin",
                "--wait-stdout",
                "--wait-stderr",
                "--timeout",
                "30000",
                "--",
                "/d",
                "/s",
                "/c",
                "echo hello",
            ],
        )
        self.assertNotIn("p@ss word", call["argv"])
        self.assertNotIn("--password", call["argv"])
        self.assertEqual(call["stdin_text"], "p@ss word")
        self.assertEqual(call["timeout_seconds"], 45.0)

    def test_guest_run_with_domain(self) -> None:
        from vm_command_mcp.vbox import CommandResult

        vbox, runner = make_vbox(lambda call: CommandResult(0, "", "", False, 1))
        vbox.guest_run(
            guest_executable="/bin/sh",
            guest_args=["-c", "id"],
            username="User",
            password="pw",
            domain="CORP",
            timeout_seconds=5,
            host_timeout_seconds=20.0,
        )
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--domain") + 1], "CORP")
        self.assertEqual(argv[-3:], ["--", "-c", "id"])
        self.assertEqual(argv[argv.index("--timeout") + 1], "5000")


class SubprocessExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        from vm_command_mcp.vbox import SubprocessExecutor

        self.executor = SubprocessExecutor(encoding="auto")

    def test_captures_output_exit_code_and_stdin(self) -> None:
        script = (
            "import sys\n"
            "data = sys.stdin.read()\n"
            "sys.stdout.write('out:' + data)\n"
            "sys.stderr.write('err-text')\n"
            "sys.exit(7)\n"
        )
        result = self.executor.run(
            [sys.executable, "-c", script], stdin_text="hello", timeout_seconds=20
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "out:hello")
        self.assertEqual(result.stderr, "err-text")
        self.assertFalse(result.host_timed_out)
        self.assertGreaterEqual(result.duration_ms, 0)

    def test_without_stdin_uses_devnull(self) -> None:
        script = "import sys; sys.stdout.write('stdin=%r' % sys.stdin.read())"
        result = self.executor.run([sys.executable, "-c", script], timeout_seconds=20)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "stdin=''")

    def test_timeout_terminates_child_and_keeps_partial_output(self) -> None:
        script = (
            "import sys, time\n"
            "sys.stdout.write('partial-output')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        started = time.monotonic()
        result = self.executor.run([sys.executable, "-c", script], timeout_seconds=0.8)
        elapsed = time.monotonic() - started
        self.assertTrue(result.host_timed_out)
        self.assertIn("partial-output", result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(elapsed, 15.0)

    def test_missing_executable_raises_vbox_error(self) -> None:
        with self.assertRaises(VBoxError) as ctx:
            self.executor.run(["definitely-not-a-real-executable-xyz"], timeout_seconds=5)
        self.assertIn("Executable not found", str(ctx.exception))
        self.assertIn("definitely-not-a-real-executable-xyz", str(ctx.exception))

    def test_explicit_encoding_is_used(self) -> None:
        from vm_command_mcp.vbox import SubprocessExecutor

        script = "import sys; sys.stdout.buffer.write(b'caf\\xe9'); sys.stdout.buffer.flush()"
        result = SubprocessExecutor(encoding="cp1252").run(
            [sys.executable, "-c", script], timeout_seconds=20
        )
        self.assertEqual(result.stdout, "café")

    def test_auto_encoding_falls_back_without_crashing(self) -> None:
        script = "import sys; sys.stdout.buffer.write(b'caf\\xe9'); sys.stdout.buffer.flush()"
        result = self.executor.run([sys.executable, "-c", script], timeout_seconds=20)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith("caf"))
        self.assertEqual(len(result.stdout), 4)

    def test_empty_argv_rejected(self) -> None:
        with self.assertRaises(VBoxError):
            self.executor.run([], timeout_seconds=5)


if __name__ == "__main__":
    unittest.main()
