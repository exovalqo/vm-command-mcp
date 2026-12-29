"""Tool implementations for vm-command-mcp.

Every guest operation goes through ``VBoxManage guestcontrol ... run``.
The host shell is never invoked with model-supplied text.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .config import Config, ConfigError, resolve_guest_password
from .vbox import CommandResult, VBoxError, VBoxManage, clean_vbox_stderr

WINDOWS_SHELL = "C:\\Windows\\System32\\cmd.exe"
POSIX_SHELL = "/bin/sh"

MAX_COMMAND_CHARS = 8000
MAX_WAIT_SECONDS = 600

NOT_RUNNING_STATES = frozenset({"poweroff", "saved", "aborted"})
RUNNING_STATES = frozenset({"running", "paused"})

_PROBE_TIMEOUT_SECONDS = 10
_PROBE_INTERVAL_SECONDS = 2.0
_STOP_POLL_INTERVAL_SECONDS = 1.0
_CONTROL_CALL_TIMEOUT_SECONDS = 30.0
_MIN_SECRET_REDACTION_LENGTH = 4

# Errors that can appear while a freshly started guest OS is still bringing up
# Guest Additions / Guest Control, and are therefore worth retrying.
_TRANSIENT_GUEST_HINTS = (
    "not ready",
    "guest execution service is not available",
    "vmm device is not available",
    "is not running",
    "currently powered off",
    "did not respond within time",
    "guest additions",
    "host safety limit",
)


def guest_shell_spec(guest_os: str, command: str) -> Tuple[str, List[str]]:
    """Map a shell command string to a guest executable and argv."""
    if guest_os == "windows":
        return WINDOWS_SHELL, ["/d", "/s", "/c", command]
    return POSIX_SHELL, ["-c", command]


def _redact(text: str, secret: str) -> str:
    if secret and len(secret) >= _MIN_SECRET_REDACTION_LENGTH and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _truncate(text: str, limit: int) -> Tuple[str, bool, int]:
    total = len(text)
    if total <= limit:
        return text, False, total
    omitted = total - limit
    marker = "\n... [output truncated: %d of %d characters omitted] ..." % (omitted, total)
    return text[:limit] + marker, True, total


class VMCommandService:
    """Implements vm_status, vm_start, vm_exec and vm_stop for one VM."""

    def __init__(
        self,
        config: Config,
        vbox: VBoxManage,
        *,
        environ: Optional[Mapping[str, str]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._vbox = vbox
        self._environ = environ
        self._clock = clock
        self._sleep = sleep

    # ------------------------------------------------------------------ helpers

    def _password(self) -> str:
        return resolve_guest_password(self._config, self._environ)

    def _check_timeout(self, timeout_seconds: Any) -> Tuple[Optional[int], Optional[str]]:
        if timeout_seconds is None:
            return self._config.default_timeout_seconds, None
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= self._config.max_timeout_seconds)
        ):
            return None, "'timeout_seconds' must be an integer between 1 and %d." % (
                self._config.max_timeout_seconds,
            )
        return timeout_seconds, None

    def _exec_failure(self, message: str, *, timeout_seconds: Optional[int] = None) -> Dict[str, Any]:
        return {
            "ok": False,
            "exit_code": None,
            "timed_out": False,
            "stdout": "",
            "stderr": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "stdout_chars": 0,
            "stderr_chars": 0,
            "duration_ms": 0,
            "timeout_seconds": timeout_seconds,
            "exit_code_note": None,
            "error": message,
        }

    # ------------------------------------------------------------------ vm_status

    def status(self) -> Dict[str, Any]:
        try:
            info = self._vbox.show_vm_info()
        except VBoxError as exc:
            return {"ok": False, "vm": self._config.vm, "error": str(exc)}
        return {
            "ok": True,
            "vm": self._config.vm,
            "name": info.name,
            "uuid": info.uuid,
            "state": info.state,
            "running": info.state == "running",
            "guest_os": self._config.guest_os,
            "ostype": info.ostype,
        }

    # ------------------------------------------------------------------ vm_exec

    def exec_command(
        self, command: Any, timeout_seconds: Optional[int] = None
    ) -> Dict[str, Any]:
        if not isinstance(command, str) or not command.strip():
            return self._exec_failure("'command' must be a non-empty string.")
        if len(command) > MAX_COMMAND_CHARS:
            return self._exec_failure(
                "'command' must be at most %d characters (got %d)."
                % (MAX_COMMAND_CHARS, len(command))
            )
        if "\x00" in command:
            return self._exec_failure("'command' must not contain NUL characters.")

        timeout, error = self._check_timeout(timeout_seconds)
        if error is not None or timeout is None:
            return self._exec_failure(error or "Invalid timeout.")

        try:
            password = self._password()
        except ConfigError as exc:
            return self._exec_failure(str(exc), timeout_seconds=timeout)

        return self._run_guest_command(command, timeout, password)

    def _run_guest_command(
        self, command: str, timeout_seconds: int, password: str
    ) -> Dict[str, Any]:
        guest_executable, guest_args = guest_shell_spec(self._config.guest_os, command)
        host_timeout = float(timeout_seconds) + self._config.host_timeout_grace_seconds
        try:
            result = self._vbox.guest_run(
                guest_executable=guest_executable,
                guest_args=guest_args,
                username=self._config.guest_username,
                password=password,
                domain=self._config.guest_domain,
                timeout_seconds=timeout_seconds,
                host_timeout_seconds=host_timeout,
            )
        except VBoxError as exc:
            return self._exec_failure(
                _redact(str(exc), password), timeout_seconds=timeout_seconds
            )
        return self._classify_result(result, timeout_seconds, password)

    def _classify_result(
        self, result: CommandResult, timeout_seconds: int, password: str
    ) -> Dict[str, Any]:
        rc = result.returncode
        raw_stderr = result.stderr or ""
        detail = clean_vbox_stderr(raw_stderr)

        ok = False
        exit_code: Optional[int] = None
        timed_out = False
        note: Optional[str] = None
        error: Optional[str] = None

        if result.host_timed_out:
            timed_out = True
            error = (
                "Command did not finish within the host safety limit "
                "(%ds command timeout + %ds grace); VBoxManage was terminated. "
                "The guest process may still be running."
                % (timeout_seconds, self._config.host_timeout_grace_seconds)
            )
        elif rc == 0:
            ok = True
            exit_code = 0
        elif 33 <= rc <= 125:
            # VBoxManage displaces guest exit codes 1..93 into 33..125.
            ok = True
            exit_code = rc - 32
        elif rc == 126:
            # VBoxManage collapses guest exit codes 94 and above into 126.
            ok = True
            exit_code = None
            note = (
                "Guest exit code was 94 or higher; VBoxManage maps such codes to "
                "126, so the exact guest exit code is unavailable."
            )
        elif rc == 20:
            timed_out = True
            error = (
                "Command timed out after %ds; VirtualBox Guest Control attempted "
                "to terminate the guest process." % timeout_seconds
            )
        elif rc == 16:
            error = (
                "Guest process exited with a non-zero exit code, but VBoxManage did "
                "not report the exact code (exit status 16)."
            )
        elif rc == 17:
            error = (
                "Guest Control could not start the guest process (exit status 17). "
                "Check that the guest shell exists and Guest Additions is running."
            )
        elif rc == 18:
            error = "Guest process was terminated by a signal (exit status 18)."
        elif rc == 19:
            error = "Guest process terminated abnormally (exit status 19)."
        elif rc == 21:
            error = (
                "Guest Control session ended because the VM or Guest Additions "
                "service stopped (exit status 21)."
            )
        elif rc == 22:
            error = "Guest command was cancelled (exit status 22)."
        else:
            error = detail or ("VBoxManage failed with exit code %d." % rc)
            lowered = (raw_stderr + "\n" + detail).lower()
            if "is not running" in lowered or "currently powered off" in lowered:
                error = (
                    "%s Hint: the VM is not running; start it with vm_start and retry."
                    % error
                )
            elif (
                "not able to logon" in lowered
                or "authentication failure" in lowered
                or "invalid user" in lowered
                or "access is denied" in lowered
            ):
                error = (
                    "%s Hint: check guest_username and the guest password "
                    "configuration." % error
                )

        stdout = _redact(result.stdout or "", password)
        stderr = _redact(raw_stderr, password)
        if error is not None:
            error = _redact(error, password)
        if note is not None:
            note = _redact(note, password)

        limit = self._config.max_output_chars
        stdout_out, stdout_truncated, stdout_total = _truncate(stdout, limit)
        stderr_out, stderr_truncated, stderr_total = _truncate(stderr, limit)
        return {
            "ok": ok,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout": stdout_out,
            "stderr": stderr_out,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "stdout_chars": stdout_total,
            "stderr_chars": stderr_total,
            "duration_ms": result.duration_ms,
            "timeout_seconds": timeout_seconds,
            "exit_code_note": note,
            "error": error,
        }

    # ------------------------------------------------------------------ vm_start

    def start(self, wait_seconds: Optional[int] = None) -> Dict[str, Any]:
        if wait_seconds is None:
            wait_seconds = self._config.start_wait_seconds
        if (
            isinstance(wait_seconds, bool)
            or not isinstance(wait_seconds, int)
            or not (0 <= wait_seconds <= MAX_WAIT_SECONDS)
        ):
            return {
                "ok": False,
                "vm": self._config.vm,
                "error": "'wait_seconds' must be an integer between 0 and %d."
                % MAX_WAIT_SECONDS,
            }

        try:
            info = self._vbox.show_vm_info()
        except VBoxError as exc:
            return {"ok": False, "vm": self._config.vm, "error": str(exc)}

        state = info.state
        if state == "running":
            return {
                "ok": True,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": True,
                "already_running": True,
                "guest_ready": None,
                "waited_seconds": 0,
            }

        resume = state == "paused"
        if resume:
            action_label = "resume"
            result = self._vbox.control_vm(
                "resume", timeout_seconds=_CONTROL_CALL_TIMEOUT_SECONDS
            )
        elif state in NOT_RUNNING_STATES:
            action_label = "start"
            host_timeout = max(
                60.0, float(wait_seconds) + self._config.host_timeout_grace_seconds
            )
            result = self._vbox.start_vm("headless", timeout_seconds=host_timeout)
        else:
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": False,
                "error": (
                    "VM is in state '%s' and cannot be started right now. Wait for "
                    "it to settle and check vm_status." % state
                ),
            }

        if result.host_timed_out:
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": False,
                "error": "VBoxManage %s did not finish in time; VirtualBox may be busy."
                % action_label,
            }
        if result.returncode != 0:
            detail = clean_vbox_stderr(result.stderr) or (
                "VBoxManage exited with code %d." % result.returncode
            )
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": False,
                "error": "Failed to %s VM: %s" % (action_label, detail),
            }

        try:
            info = self._vbox.show_vm_info()
        except VBoxError as exc:
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "error": "VBoxManage %s succeeded but the VM state could not be read: %s"
                % (action_label, exc),
            }

        if info.state != "running":
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": info.state,
                "running": False,
                "already_running": False,
                "guest_ready": None,
                "error": "VM is in state '%s' after trying to %s it."
                % (info.state, action_label),
            }

        world: Dict[str, Any] = {
            "vm": self._config.vm,
            "name": info.name,
            "state": "running",
            "running": True,
            "already_running": False,
        }
        if wait_seconds == 0:
            world.update({"ok": True, "guest_ready": None, "waited_seconds": 0})
            return world

        started = self._clock()
        ready, guest_error = self._wait_for_guest(started + wait_seconds)
        waited = round(max(0.0, self._clock() - started), 1)
        if ready:
            world.update({"ok": True, "guest_ready": True, "waited_seconds": waited})
            return world

        try:
            state_now = self._vbox.show_vm_info().state
        except VBoxError:
            state_now = "running"
        running_now = state_now == "running"
        if not running_now:
            message = "VM is no longer running after starting it (state: %s)." % state_now
            if guest_error:
                message += " Last Guest Control error: %s" % guest_error
        else:
            message = (
                "VM started, but Guest Control did not become ready within %ds. "
                "The guest may still be booting, or Guest Additions / the guest "
                "credentials may be wrong. Last error: %s"
                % (wait_seconds, guest_error or "none")
            )
        world.update(
            {
                "ok": False,
                "state": state_now,
                "running": running_now,
                "guest_ready": False,
                "waited_seconds": waited,
                "error": message,
            }
        )
        return world

    def _wait_for_guest(self, deadline: float) -> Tuple[bool, Optional[str]]:
        try:
            password = self._password()
        except ConfigError as exc:
            return False, str(exc)

        last_error: Optional[str] = None
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False, last_error
            probe_timeout = max(
                1, int(min(float(_PROBE_TIMEOUT_SECONDS), remaining))
            )
            payload = self._run_guest_command("exit 0", probe_timeout, password)
            if payload.get("ok") and payload.get("exit_code") == 0:
                return True, None
            last_error = payload.get("error") or "Guest Control readiness probe failed."
            if not self._is_transient_guest_error(payload, last_error):
                return False, last_error
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False, last_error
            self._sleep(min(_PROBE_INTERVAL_SECONDS, remaining))

    @staticmethod
    def _is_transient_guest_error(payload: Mapping[str, Any], error: str) -> bool:
        if payload.get("timed_out"):
            return True
        lowered = error.lower()
        return any(hint in lowered for hint in _TRANSIENT_GUEST_HINTS)

    # ------------------------------------------------------------------ vm_stop

    def stop(self, force: bool = False, wait_seconds: Optional[int] = None) -> Dict[str, Any]:
        if not isinstance(force, bool):
            return {"ok": False, "vm": self._config.vm, "error": "'force' must be a boolean."}
        if wait_seconds is None:
            wait_seconds = self._config.stop_wait_seconds
        if (
            isinstance(wait_seconds, bool)
            or not isinstance(wait_seconds, int)
            or not (1 <= wait_seconds <= MAX_WAIT_SECONDS)
        ):
            return {
                "ok": False,
                "vm": self._config.vm,
                "error": "'wait_seconds' must be an integer between 1 and %d."
                % MAX_WAIT_SECONDS,
            }

        try:
            info = self._vbox.show_vm_info()
        except VBoxError as exc:
            return {"ok": False, "vm": self._config.vm, "error": str(exc)}

        state = info.state
        if state in NOT_RUNNING_STATES:
            return {
                "ok": True,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": False,
                "stopped": True,
                "already_stopped": True,
                "forced": force,
                "waited_seconds": 0,
            }

        action = "poweroff" if force else "acpipowerbutton"
        result = self._vbox.control_vm(
            action, timeout_seconds=_CONTROL_CALL_TIMEOUT_SECONDS
        )
        if result.host_timed_out:
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": state,
                "running": state == "running",
                "stopped": False,
                "forced": force,
                "error": "VBoxManage controlvm %s did not finish in time; VirtualBox may be busy."
                % action,
            }
        if result.returncode != 0:
            detail = clean_vbox_stderr(result.stderr) or (
                "VBoxManage exited with code %d." % result.returncode
            )
            current_state = state
            try:
                current_state = self._vbox.show_vm_info().state
            except VBoxError:
                pass
            if current_state in NOT_RUNNING_STATES:
                return {
                    "ok": True,
                    "vm": self._config.vm,
                    "name": info.name,
                    "state": current_state,
                    "running": False,
                    "stopped": True,
                    "already_stopped": True,
                    "forced": force,
                    "waited_seconds": 0,
                }
            message = "Failed to request %s: %s" % (
                "immediate power off" if force else "ACPI shutdown",
                detail,
            )
            if not force:
                message += " Use force=true to power the VM off immediately."
            return {
                "ok": False,
                "vm": self._config.vm,
                "name": info.name,
                "state": current_state,
                "running": current_state == "running",
                "stopped": False,
                "forced": force,
                "error": message,
            }

        started = self._clock()
        deadline = started + wait_seconds
        current_state = state
        while True:
            try:
                current_state = self._vbox.show_vm_info().state
            except VBoxError as exc:
                return {
                    "ok": False,
                    "vm": self._config.vm,
                    "name": info.name,
                    "state": None,
                    "running": None,
                    "stopped": False,
                    "forced": force,
                    "error": "Lost track of VM state while waiting for shutdown: %s" % exc,
                }
            if current_state in NOT_RUNNING_STATES:
                return {
                    "ok": True,
                    "vm": self._config.vm,
                    "name": info.name,
                    "state": current_state,
                    "running": False,
                    "stopped": True,
                    "already_stopped": False,
                    "forced": force,
                    "waited_seconds": round(max(0.0, self._clock() - started), 1),
                }
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            self._sleep(min(_STOP_POLL_INTERVAL_SECONDS, remaining))

        message = "VM did not stop within %ds (state: %s)." % (wait_seconds, current_state)
        if not force:
            message += " Use force=true to power it off immediately."
        return {
            "ok": False,
            "vm": self._config.vm,
            "name": info.name,
            "state": current_state,
            "running": current_state == "running",
            "stopped": False,
            "already_stopped": False,
            "forced": force,
            "waited_seconds": round(max(0.0, self._clock() - started), 1),
            "error": message,
        }
