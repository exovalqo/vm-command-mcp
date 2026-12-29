from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from vm_command_mcp.service import WINDOWS_SHELL, guest_shell_spec
from vm_command_mcp.vbox import CommandResult
from tests.fakes import (
    FAKE_VBOX,
    TEST_PASSWORD,
    FakeClock,
    build_service,
    make_config,
    make_env,
    vm_info_text,
)

CMD = [
    "--exe",
    WINDOWS_SHELL,
    "--username",
    "Tester",
    "--passwordfile",
    "stdin",
    "--wait-stdout",
    "--wait-stderr",
]


def err(text: str) -> CommandResult:
    return CommandResult(1, "", text, False, 10)


def showvminfo(state: str, *, name: str = "Test VM") -> CommandResult:
    return CommandResult(0, vm_info_text(state=state, name=name), "", False, 5)


class StatusTests(unittest.TestCase):
    def test_status_running(self) -> None:
        service, runner, _ = build_service(lambda call: showvminfo("running"))
        payload = service.status()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["vm"], "test-vm")
        self.assertEqual(payload["name"], "Test VM")
        self.assertEqual(payload["state"], "running")
        self.assertTrue(payload["running"])
        self.assertEqual(payload["guest_os"], "windows")
        self.assertEqual(payload["ostype"], "Windows 10 (64-bit)")
        self.assertEqual(
            runner.calls[0]["argv"],
            [FAKE_VBOX, "showvminfo", "test-vm", "--machinereadable"],
        )
        self.assertIsNone(runner.calls[0]["stdin_text"])

    def test_status_not_found(self) -> None:
        service, _, _ = build_service(
            lambda call: err(
                "VBoxManage.exe: error: Could not find a registered machine named 'test-vm'\n"
                "VBoxManage.exe: error: Details: code VBOX_E_OBJECT_NOT_FOUND (0x80bb0001)\n"
            )
        )
        payload = service.status()
        self.assertFalse(payload["ok"])
        self.assertIn("was not found in VirtualBox", payload["error"])
        self.assertNotIn("Details:", payload["error"])


class ExecTests(unittest.TestCase):
    def test_windows_success(self) -> None:
        service, runner, _ = build_service(
            lambda call: CommandResult(0, "hello\r\n", "", False, 42)
        )
        payload = service.exec_command("echo hello", timeout_seconds=30)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["exit_code"], 0)
        self.assertFalse(payload["timed_out"])
        self.assertEqual(payload["stdout"], "hello\r\n")
        self.assertEqual(payload["stderr"], "")
        self.assertFalse(payload["stdout_truncated"])
        self.assertEqual(payload["duration_ms"], 42)
        self.assertEqual(payload["timeout_seconds"], 30)
        self.assertIsNone(payload["error"])
        self.assertIsNone(payload["exit_code_note"])

        call = runner.calls[0]
        self.assertEqual(
            call["argv"],
            [
                FAKE_VBOX,
                "guestcontrol",
                "test-vm",
                "run",
                "--exe",
                WINDOWS_SHELL,
                "--username",
                "Tester",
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
        self.assertEqual(call["stdin_text"], TEST_PASSWORD)
        self.assertNotIn(TEST_PASSWORD, " ".join(call["argv"]))
        self.assertEqual(call["timeout_seconds"], 45.0)  # 30s guest timeout + 15s grace

    def test_linux_shell_domain_and_defaults(self) -> None:
        config = make_config(
            guest_os="linux",
            guest_username="root",
            guest_domain="example.com",
            default_timeout_seconds=20,
            host_timeout_grace_seconds=5,
        )
        service, runner, _ = build_service(
            lambda call: CommandResult(0, "Linux\n", "", False, 3), config=config
        )
        payload = service.exec_command("uname -s")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["timeout_seconds"], 20)
        call = runner.calls[0]
        self.assertEqual(
            call["argv"][-9:],
            [
                "--wait-stdout",
                "--wait-stderr",
                "--timeout",
                "20000",
                "--domain",
                "example.com",
                "--",
                "-c",
                "uname -s",
            ],
        )
        self.assertEqual(call["argv"][call["argv"].index("--exe") + 1], "/bin/sh")
        self.assertEqual(call["argv"][call["argv"].index("--username") + 1], "root")
        self.assertEqual(call["timeout_seconds"], 25.0)

    def test_exit_code_mapping(self) -> None:
        cases = {0: 0, 33: 1, 60: 28, 125: 93}
        for vbox_rc, guest_rc in cases.items():
            service, _, _ = build_service(
                lambda call, rc=vbox_rc: CommandResult(rc, "", "", False, 1)
            )
            payload = service.exec_command("exit", timeout_seconds=5)
            self.assertTrue(payload["ok"], vbox_rc)
            self.assertEqual(payload["exit_code"], guest_rc, vbox_rc)
            self.assertFalse(payload["timed_out"])
            self.assertIsNone(payload["error"])

    def test_large_guest_exit_code_is_collapsed_to_126(self) -> None:
        service, _, _ = build_service(lambda call: CommandResult(126, "out", "", False, 1))
        payload = service.exec_command("exit 200", timeout_seconds=5)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["exit_code"])
        self.assertIn("126", payload["exit_code_note"])
        self.assertIn("94", payload["exit_code_note"])
        self.assertIsNone(payload["error"])

    def test_guest_side_timeout(self) -> None:
        service, _, _ = build_service(
            lambda call: CommandResult(20, "before-timeout\n", "", False, 5001)
        )
        payload = service.exec_command("ping -t localhost", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["timed_out"])
        self.assertIsNone(payload["exit_code"])
        self.assertIn("timed out after 5s", payload["error"])
        self.assertIn("Guest Control", payload["error"])
        self.assertEqual(payload["stdout"], "before-timeout\n")

    def test_vm_not_running_error_has_hint(self) -> None:
        service, _, _ = build_service(
            lambda call: err(
                'VBoxManage.exe: error: Machine "test-vm" is not running (currently powered off)!\n'
                "VBoxManage.exe: error: Details: code VBOX_E_INVALID_VM_STATE\n"
            )
        )
        payload = service.exec_command("whoami", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["timed_out"])
        self.assertIn("is not running", payload["error"])
        self.assertIn("vm_start", payload["error"])
        self.assertNotIn("Details:", payload["error"])

    def test_authentication_error_has_hint_and_no_secret(self) -> None:
        service, _, _ = build_service(
            lambda call: err(
                "VBoxManage.exe: error: Guest Control failed: The specified user was not able "
                "to logon on guest (VERR_AUTHENTICATION_FAILURE)\n"
            )
        )
        payload = service.exec_command("whoami", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("not able to logon on guest", payload["error"])
        self.assertIn("Hint: check guest_username and the guest password", payload["error"])
        self.assertNotIn(TEST_PASSWORD, str(payload))

    def test_other_guest_control_exit_codes(self) -> None:
        for rc, expected in (
            (16, "exact code"),
            (17, "could not start the guest process"),
            (18, "terminated by a signal"),
            (19, "terminated abnormally"),
            (21, "vm or guest additions service stopped"),
            (22, "cancelled"),
        ):
            service, _, _ = build_service(lambda call, code=rc: CommandResult(code, "", "", False, 1))
            payload = service.exec_command("x", timeout_seconds=5)
            self.assertFalse(payload["ok"], rc)
            self.assertIsNone(payload["exit_code"])
            self.assertIn(expected, payload["error"].lower(), rc)

    def test_host_safety_timeout(self) -> None:
        service, _, _ = build_service(
            lambda call: CommandResult(1, "partial", "", True, 45000)
        )
        payload = service.exec_command("sleep", timeout_seconds=30)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["timed_out"])
        self.assertIsNone(payload["exit_code"])
        self.assertEqual(payload["stdout"], "partial")
        self.assertIn("host safety limit", payload["error"])
        self.assertIn("may still be running", payload["error"])

    def test_output_truncation(self) -> None:
        config = make_config(max_output_chars=100)
        service, _, _ = build_service(
            lambda call: CommandResult(0, "a" * 250, "b" * 150, False, 1), config=config
        )
        payload = service.exec_command("lots", timeout_seconds=5)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["stdout_truncated"])
        self.assertTrue(payload["stderr_truncated"])
        self.assertEqual(payload["stdout_chars"], 250)
        self.assertEqual(payload["stderr_chars"], 150)
        self.assertTrue(payload["stdout"].startswith("a" * 100))
        self.assertIn("output truncated: 150 of 250 characters omitted", payload["stdout"])
        self.assertTrue(payload["stderr"].startswith("b" * 100))
        self.assertIn("output truncated: 50 of 150 characters omitted", payload["stderr"])

    def test_small_output_is_not_truncated(self) -> None:
        service, _, _ = build_service(lambda call: CommandResult(0, "x" * 100, "", False, 1))
        payload = service.exec_command("small", timeout_seconds=5)
        self.assertFalse(payload["stdout_truncated"])
        self.assertEqual(payload["stdout"], "x" * 100)
        self.assertEqual(payload["stdout_chars"], 100)

    def test_secret_is_redacted_from_all_outputs(self) -> None:
        password = "s3cret-pass"
        service, _, _ = build_service(
            lambda call: CommandResult(
                1,
                "echoed %s" % password,
                "VBoxManage.exe: error: failure with %s in it\n" % password,
                False,
                1,
            )
        )
        payload = service.exec_command("x", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertNotIn(password, str(payload))
        self.assertIn("[REDACTED]", payload["stdout"])
        self.assertIn("[REDACTED]", payload["stderr"])
        self.assertIn("[REDACTED]", payload["error"])

    def test_password_can_come_from_password_file(self) -> None:
        with TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / "guest-pw.txt"
            pw_file.write_text("file-password\r\nignored-second-line\n", encoding="utf-8")
            config = make_config(guest_password_env=None, guest_password_file=str(pw_file))
            service, runner, _ = build_service(
                lambda call: CommandResult(0, "", "", False, 1), config=config, env={}
            )
            payload = service.exec_command("echo hi", timeout_seconds=5)
            self.assertTrue(payload["ok"])
            self.assertEqual(runner.calls[0]["stdin_text"], "file-password")

    def test_missing_password_configuration_never_runs_vboxmanage(self) -> None:
        service, runner, _ = build_service(
            lambda call: CommandResult(0, "", "", False, 1), env={}
        )
        payload = service.exec_command("echo hi", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("Guest password is not configured", payload["error"])
        self.assertIn("VM_COMMAND_MCP_TEST_PASSWORD", payload["error"])
        self.assertEqual(runner.calls, [])

    def test_invalid_arguments(self) -> None:
        service, runner, _ = build_service(lambda call: CommandResult(0, "", "", False, 1))
        bad_calls = [
            ("", None),
            ("   ", None),
            (None, None),
            (123, None),
            ("a" * 8001, None),
            ("echo\x00hi", None),
            ("echo hi", 0),
            ("echo hi", -5),
            ("echo hi", 601),
            ("echo hi", True),
            ("echo hi", "30"),
            ("echo hi", 1.5),
        ]
        for command, timeout in bad_calls:
            payload = service.exec_command(command, timeout_seconds=timeout)
            self.assertFalse(payload["ok"], (command, timeout))
            self.assertTrue(payload["error"])
            self.assertFalse(payload["timed_out"])
            self.assertIn("stdout", payload)
        self.assertEqual(runner.calls, [])

    def test_vboxmanage_launch_failure_becomes_tool_error(self) -> None:
        class RaisingRunner:
            def run(self, argv, *, stdin_text=None, timeout_seconds=30.0):
                from vm_command_mcp.vbox import VBoxError

                raise VBoxError("Executable not found: %s" % argv[0])

        from vm_command_mcp.vbox import VBoxManage
        from vm_command_mcp.service import VMCommandService

        config = make_config()
        service = VMCommandService(
            config,
            VBoxManage(config.vboxmanage_path, config.vm, runner=RaisingRunner()),
            environ=make_env(),
        )
        payload = service.exec_command("echo hi", timeout_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("Executable not found", payload["error"])
        self.assertFalse(payload["timed_out"])


class StartTests(unittest.TestCase):
    def test_already_running(self) -> None:
        service, runner, _ = build_service(lambda call: showvminfo("running"))
        payload = service.start(wait_seconds=30)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["already_running"])
        self.assertTrue(payload["running"])
        self.assertEqual(payload["state"], "running")
        self.assertIsNone(payload["guest_ready"])
        self.assertEqual(payload["waited_seconds"], 0)
        self.assertEqual(len(runner.calls), 1)  # only showvminfo; no startvm/guestcontrol

    def test_poweroff_starts_headless_and_waits_for_guest(self) -> None:
        state = {"vm": "poweroff", "probes": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                self.assertEqual(argv, [FAKE_VBOX, "startvm", "test-vm", "--type", "headless"])
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 120)
            if argv[1] == "guestcontrol":
                state["probes"] += 1
                self.assertEqual(call["stdin_text"], TEST_PASSWORD)
                self.assertEqual(argv[-5:], ["--", "/d", "/s", "/c", "exit 0"])
                if state["probes"] < 3:
                    return err(
                        "VBoxManage.exe: error: Guest Control failed: The guest execution "
                        "service is not ready (yet)\n"
                    )
                return CommandResult(0, "", "", False, 30)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, runner, clock = build_service(handler)
        payload = service.start(wait_seconds=10)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["guest_ready"])
        self.assertTrue(payload["running"])
        self.assertFalse(payload["already_running"])
        self.assertEqual(payload["state"], "running")
        self.assertEqual(payload["waited_seconds"], 4.0)
        self.assertEqual(state["probes"], 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0])
        self.assertEqual(
            [call["argv"][1] for call in runner.calls],
            ["showvminfo", "startvm", "showvminfo", "guestcontrol", "guestcontrol", "guestcontrol"],
        )
        # First probe asks Guest Control for 10s and allows 10s + 15s grace on the host.
        self.assertEqual(runner.calls[3]["argv"][runner.calls[3]["argv"].index("--timeout") + 1], "10000")
        self.assertEqual(runner.calls[3]["timeout_seconds"], 25.0)

    def test_wait_zero_skips_guest_probe(self) -> None:
        state = {"vm": "poweroff"}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 100)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, runner, _ = build_service(handler)
        payload = service.start(wait_seconds=0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["guest_ready"])
        self.assertEqual(payload["waited_seconds"], 0)
        self.assertEqual([call["argv"][1] for call in runner.calls], ["showvminfo", "startvm", "showvminfo"])

    def test_saved_vm_is_started(self) -> None:
        state = {"vm": "saved"}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                self.assertEqual(argv, [FAKE_VBOX, "startvm", "test-vm", "--type", "headless"])
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 50)
            if argv[1] == "guestcontrol":
                return CommandResult(0, "", "", False, 10)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, _ = build_service(handler)
        payload = service.start(wait_seconds=0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"], "running")

    def test_paused_vm_is_resumed(self) -> None:
        state = {"vm": "paused"}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "controlvm":
                self.assertEqual(argv, [FAKE_VBOX, "controlvm", "test-vm", "resume"])
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 20)
            if argv[1] == "guestcontrol":
                return CommandResult(0, "", "", False, 10)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, _ = build_service(handler)
        payload = service.start(wait_seconds=5)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["guest_ready"])
        self.assertEqual(payload["state"], "running")

    def test_transient_state_cannot_be_started(self) -> None:
        service, runner, _ = build_service(lambda call: showvminfo("stopping"))
        payload = service.start(wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["state"], "stopping")
        self.assertFalse(payload["running"])
        self.assertIn("cannot be started", payload["error"])
        self.assertEqual(len(runner.calls), 1)

    def test_startvm_failure(self) -> None:
        calls = []

        def handler(call):
            calls.append(call["argv"][1])
            if call["argv"][1] == "showvminfo":
                return showvminfo("poweroff")
            return err(
                "VBoxManage.exe: error: The machine 'test-vm' is already locked for a session "
                "(or being unlocked)\nVBoxManage.exe: error: Details: code VBOX_E_INVALID_OBJECT_STATE\n"
            )

        service, _, _ = build_service(handler)
        payload = service.start(wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("Failed to start VM:", payload["error"])
        self.assertIn("already locked", payload["error"])
        self.assertNotIn("Details:", payload["error"])
        self.assertEqual(calls, ["showvminfo", "startvm"])

    def test_startvm_host_timeout(self) -> None:
        def handler(call):
            if call["argv"][1] == "showvminfo":
                return showvminfo("poweroff")
            return CommandResult(1, "", "", True, 60000)

        service, _, _ = build_service(handler)
        payload = service.start(wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("did not finish in time", payload["error"])

    def test_guest_never_becomes_ready(self) -> None:
        state = {"vm": "poweroff", "probes": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 100)
            if argv[1] == "guestcontrol":
                state["probes"] += 1
                return err(
                    "VBoxManage.exe: error: Guest Control failed: The guest execution service "
                    "is not ready (yet)\n"
                )
            raise AssertionError("unexpected argv %r" % (argv,))

        service, runner, clock = build_service(handler)
        payload = service.start(wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["running"])
        self.assertFalse(payload["guest_ready"])
        self.assertEqual(payload["state"], "running")
        self.assertEqual(payload["waited_seconds"], 5.0)
        self.assertIn("did not become ready within 5s", payload["error"])
        self.assertIn("not ready", payload["error"])
        self.assertEqual(state["probes"], 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0, 1.0])
        self.assertEqual(
            [call["argv"][1] for call in runner.calls],
            ["showvminfo", "startvm", "showvminfo", "guestcontrol", "guestcontrol", "guestcontrol", "showvminfo"],
        )

    def test_authentication_failure_stops_waiting_immediately(self) -> None:
        state = {"vm": "poweroff", "probes": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 100)
            if argv[1] == "guestcontrol":
                state["probes"] += 1
                return err(
                    "VBoxManage.exe: error: Guest Control failed: The specified user was not "
                    "able to logon on guest (VERR_AUTHENTICATION_FAILURE)\n"
                )
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, clock = build_service(handler)
        payload = service.start(wait_seconds=30)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["running"])
        self.assertFalse(payload["guest_ready"])
        self.assertIn("did not become ready within 30s", payload["error"])
        self.assertIn("not able to logon on guest", payload["error"])
        self.assertEqual(state["probes"], 1)
        self.assertEqual(clock.sleeps, [])

    def test_missing_password_fails_readiness_cleanly(self) -> None:
        state = {"vm": "poweroff", "probes": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 100)
            if argv[1] == "guestcontrol":
                state["probes"] += 1
                return CommandResult(0, "", "", False, 10)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, clock = build_service(handler, env={})
        payload = service.start(wait_seconds=10)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["running"])
        self.assertFalse(payload["guest_ready"])
        self.assertIn("Guest password is not configured", payload["error"])
        self.assertEqual(state["probes"], 0)
        self.assertEqual(clock.sleeps, [])

    def test_vm_stops_during_readiness_wait(self) -> None:
        state = {"vm": "poweroff", "probes": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "startvm":
                state["vm"] = "running"
                return CommandResult(0, "", "", False, 100)
            if argv[1] == "guestcontrol":
                state["probes"] += 1
                state["vm"] = "poweroff"
                return err('VBoxManage.exe: error: Machine "test-vm" is not running (currently powered off)!\n')
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, clock = build_service(handler)
        payload = service.start(wait_seconds=4)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["running"])
        self.assertEqual(payload["state"], "poweroff")
        self.assertIn("no longer running after starting it (state: poweroff)", payload["error"])
        self.assertEqual(payload["waited_seconds"], 4.0)

    def test_invalid_wait_seconds(self) -> None:
        service, runner, _ = build_service(lambda call: showvminfo("poweroff"))
        for bad in (-1, 601, True, "10", 1.5):
            payload = service.start(wait_seconds=bad)
            self.assertFalse(payload["ok"])
            self.assertIn("wait_seconds", payload["error"])
        self.assertEqual(runner.calls, [])


class StopTests(unittest.TestCase):
    def test_already_stopped_states(self) -> None:
        for state in ("poweroff", "saved", "aborted"):
            service, runner, _ = build_service(lambda call, s=state: showvminfo(s))
            payload = service.stop(force=False, wait_seconds=10)
            self.assertTrue(payload["ok"], state)
            self.assertTrue(payload["already_stopped"])
            self.assertTrue(payload["stopped"])
            self.assertFalse(payload["running"])
            self.assertEqual(payload["state"], state)
            self.assertEqual(payload["waited_seconds"], 0)
            self.assertEqual(len(runner.calls), 1)

    def test_graceful_shutdown_success(self) -> None:
        state = {"vm": "running", "polls_after_control": 0}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                result = showvminfo(state["vm"])
                # The first poll sees "stopping"; the second poll issues the
                # command that flips the VM to poweroff for the third poll.
                if state["vm"] == "stopping":
                    state["polls_after_control"] += 1
                    if state["polls_after_control"] >= 2:
                        state["vm"] = "poweroff"
                return result
            if argv[1] == "controlvm":
                self.assertEqual(argv, [FAKE_VBOX, "controlvm", "test-vm", "acpipowerbutton"])
                state["vm"] = "stopping"
                return CommandResult(0, "", "", False, 15)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, runner, clock = build_service(handler)
        payload = service.stop(force=False, wait_seconds=10)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["stopped"])
        self.assertFalse(payload["already_stopped"])
        self.assertFalse(payload["running"])
        self.assertFalse(payload["forced"])
        self.assertEqual(payload["state"], "poweroff")
        self.assertEqual(payload["waited_seconds"], 2.0)
        self.assertEqual(clock.sleeps, [1.0, 1.0])
        self.assertEqual(
            [call["argv"][1] for call in runner.calls],
            ["showvminfo", "controlvm", "showvminfo", "showvminfo", "showvminfo"],
        )

    def test_force_poweroff(self) -> None:
        state = {"vm": "running"}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "controlvm":
                self.assertEqual(argv, [FAKE_VBOX, "controlvm", "test-vm", "poweroff"])
                state["vm"] = "poweroff"
                return CommandResult(0, "", "", False, 15)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, _, _ = build_service(handler)
        payload = service.stop(force=True, wait_seconds=10)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["stopped"])
        self.assertTrue(payload["forced"])
        self.assertEqual(payload["state"], "poweroff")
        self.assertEqual(payload["waited_seconds"], 0.0)

    def test_graceful_shutdown_timeout(self) -> None:
        state = {"vm": "running"}

        def handler(call):
            argv = call["argv"]
            if argv[1] == "showvminfo":
                return showvminfo(state["vm"])
            if argv[1] == "controlvm":
                self.assertEqual(argv[-1], "acpipowerbutton")
                return CommandResult(0, "", "", False, 15)
            raise AssertionError("unexpected argv %r" % (argv,))

        service, runner, clock = build_service(handler)
        payload = service.stop(force=False, wait_seconds=3)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["stopped"])
        self.assertTrue(payload["running"])
        self.assertEqual(payload["state"], "running")
        self.assertEqual(payload["waited_seconds"], 3.0)
        self.assertIn("did not stop within 3s", payload["error"])
        self.assertIn("force=true", payload["error"])
        self.assertEqual(clock.sleeps, [1.0, 1.0, 1.0])
        self.assertEqual(
            [call["argv"][1] for call in runner.calls],
            ["showvminfo", "controlvm", "showvminfo", "showvminfo", "showvminfo", "showvminfo"],
        )

    def test_controlvm_failure(self) -> None:
        service, _, _ = build_service(
            lambda call: showvminfo("running")
            if call["argv"][1] == "showvminfo"
            else err("VBoxManage.exe: error: Some control failure\nVBoxManage.exe: error: Context: \"x\"\n")
        )
        payload = service.stop(force=False, wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["stopped"])
        self.assertIn("Failed to request ACPI shutdown: Some control failure", payload["error"])
        self.assertIn("Use force=true", payload["error"])
        self.assertNotIn("Context:", payload["error"])

    def test_force_control_failure_has_no_graceful_hint(self) -> None:
        service, _, _ = build_service(
            lambda call: showvminfo("running")
            if call["argv"][1] == "showvminfo"
            else err("VBoxManage.exe: error: Some control failure\n")
        )
        payload = service.stop(force=True, wait_seconds=5)
        self.assertFalse(payload["ok"])
        self.assertIn("Failed to request immediate power off: Some control failure", payload["error"])
        self.assertNotIn("force=true", payload["error"])

    def test_invalid_arguments(self) -> None:
        service, runner, _ = build_service(lambda call: showvminfo("running"))
        for force, wait in (("yes", 5), (1, 5), (False, 0), (False, 601), (False, True), (False, "5")):
            payload = service.stop(force=force, wait_seconds=wait)  # type: ignore[arg-type]
            self.assertFalse(payload["ok"], (force, wait))
            self.assertTrue(payload["error"])
        self.assertEqual(runner.calls, [])


class GuestShellSpecTests(unittest.TestCase):
    def test_windows(self) -> None:
        self.assertEqual(
            guest_shell_spec("windows", "dir C:\\ & echo done"),
            (r"C:\Windows\System32\cmd.exe", ["/d", "/s", "/c", "dir C:\\ & echo done"]),
        )

    def test_linux(self) -> None:
        self.assertEqual(
            guest_shell_spec("linux", "echo $HOME; id"),
            ("/bin/sh", ["-c", "echo $HOME; id"]),
        )


if __name__ == "__main__":
    unittest.main()
