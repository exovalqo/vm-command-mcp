"""Thin, argv-only wrapper around the VirtualBox ``VBoxManage`` CLI.

Only a fixed set of VBoxManage subcommands is ever invoked (``showvminfo``,
``startvm``, ``controlvm``, ``guestcontrol run``, ``--version``). Nothing here
runs a host shell, and guest commands are only ever passed as separate argv
entries after ``--`` to ``guestcontrol run``.
"""

from __future__ import annotations

import locale
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    host_timed_out: bool = False
    duration_ms: int = 0


class VBoxError(Exception):
    """VBoxManage could not be launched or an inspection command failed."""

    def __init__(self, message: str, *, result: Optional[CommandResult] = None) -> None:
        super().__init__(message)
        self.result = result


@dataclass
class VMInfo:
    name: str
    uuid: str
    state: str
    ostype: str
    raw: Dict[str, str]


def _decode(data: bytes, encoding: str) -> str:
    if encoding == "auto":
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        candidates: List[str] = []
        if os.name == "nt":
            try:
                import ctypes

                candidates.append("cp%d" % int(ctypes.windll.kernel32.GetOEMCP()))
            except Exception:
                pass
        try:
            candidates.append(locale.getpreferredencoding(False))
        except Exception:
            pass
        for candidate in candidates:
            if not candidate:
                continue
            try:
                return data.decode(candidate, errors="replace")
            except LookupError:
                continue
        return data.decode("utf-8", errors="replace")
    return data.decode(encoding, errors="replace")


class SubprocessExecutor:
    """Run one host executable with argv, bounded time, and captured pipes."""

    def __init__(self, encoding: str = "auto") -> None:
        self._encoding = encoding

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: Optional[str] = None,
        timeout_seconds: float = 30.0,
    ) -> CommandResult:
        if not argv:
            raise VBoxError("Cannot run an empty command.")
        start = time.monotonic()
        popen_kwargs: Dict[str, object] = {
            "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(list(argv), **popen_kwargs)  # type: ignore[arg-type]
        except FileNotFoundError as exc:
            raise VBoxError("Executable not found: %s" % argv[0]) from exc
        except OSError as exc:
            raise VBoxError("Could not start %s: %s" % (argv[0], exc)) from exc

        input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        host_timed_out = False
        try:
            out_bytes, err_bytes = proc.communicate(
                input=input_bytes, timeout=max(0.1, float(timeout_seconds))
            )
        except subprocess.TimeoutExpired:
            host_timed_out = True
            self._terminate(proc)
            try:
                out_bytes, err_bytes = proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                out_bytes, err_bytes = proc.communicate()

        duration_ms = int((time.monotonic() - start) * 1000)
        returncode = proc.returncode if proc.returncode is not None else -1
        return CommandResult(
            returncode=returncode,
            stdout=_decode(out_bytes or b"", self._encoding),
            stderr=_decode(err_bytes or b"", self._encoding),
            host_timed_out=host_timed_out,
            duration_ms=duration_ms,
        )

    @staticmethod
    def _terminate(proc: "subprocess.Popen[bytes]") -> None:
        """Best-effort graceful cancel (as Ctrl+Break for VBoxManage), then kill."""
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass


_VBOX_PREFIX_RE = re.compile(
    r"^\s*VBoxManage(?:\.exe)?:\s*(?:(?:error|warning):\s*)?", re.IGNORECASE
)


def clean_vbox_stderr(stderr: str) -> str:
    """Strip VBoxManage noise from its diagnostics, keeping the useful message."""
    lines: List[str] = []
    for raw_line in (stderr or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = _VBOX_PREFIX_RE.sub("", line).strip()
        if not line:
            continue
        if line.startswith(("Details:", "Context:")):
            continue
        lines.append(line)
    return "\n".join(lines) or (stderr or "").strip()


def parse_machinereadable(text: str) -> Dict[str, str]:
    """Parse ``VBoxManage showvminfo --machinereadable`` key=value output."""
    data: Dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        data[key] = value
    return data


_INFO_TIMEOUT_SECONDS = 20.0
_CONTROL_TIMEOUT_SECONDS = 30.0
_VERSION_TIMEOUT_SECONDS = 10.0


class VBoxManage:
    """Fixed-subcommand VBoxManage adapter bound to one configured VM."""

    def __init__(
        self,
        executable: str,
        vm: str,
        *,
        runner: Optional[SubprocessExecutor] = None,
        encoding: str = "auto",
    ) -> None:
        self._executable = executable
        self._vm = vm
        self._runner = runner or SubprocessExecutor(encoding=encoding)

    @property
    def vm(self) -> str:
        return self._vm

    def _run(
        self,
        args: Sequence[str],
        *,
        timeout_seconds: float,
        stdin_text: Optional[str] = None,
    ) -> CommandResult:
        return self._runner.run(
            [self._executable, *args],
            stdin_text=stdin_text,
            timeout_seconds=timeout_seconds,
        )

    def version(self) -> str:
        result = self._run(["--version"], timeout_seconds=_VERSION_TIMEOUT_SECONDS)
        if result.host_timed_out:
            raise VBoxError("VBoxManage --version timed out.", result=result)
        if result.returncode != 0:
            detail = clean_vbox_stderr(result.stderr) or (
                "VBoxManage exited with code %d." % result.returncode
            )
            raise VBoxError("Could not query VBoxManage version: %s" % detail, result=result)
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise VBoxError(
                "VBoxManage --version returned no version information.", result=result
            )
        return lines[0]

    def show_vm_info(self) -> VMInfo:
        result = self._run(
            ["showvminfo", self._vm, "--machinereadable"],
            timeout_seconds=_INFO_TIMEOUT_SECONDS,
        )
        if result.host_timed_out:
            raise VBoxError(
                "Timed out waiting for VBoxManage showvminfo (VirtualBox may be busy).",
                result=result,
            )
        if result.returncode != 0:
            detail = clean_vbox_stderr(result.stderr) or (
                "VBoxManage exited with code %d." % result.returncode
            )
            lowered = (result.stderr or "").lower()
            if (
                "could not find a registered machine" in lowered
                or "vbox_e_object_not_found" in lowered
            ):
                raise VBoxError(
                    "VM '%s' was not found in VirtualBox (%s)." % (self._vm, detail),
                    result=result,
                )
            raise VBoxError(
                "Could not inspect VM '%s': %s" % (self._vm, detail), result=result
            )
        data = parse_machinereadable(result.stdout)
        if "name" not in data or "VMState" not in data:
            raise VBoxError(
                "Unexpected output from VBoxManage showvminfo --machinereadable.",
                result=result,
            )
        return VMInfo(
            name=data.get("name", ""),
            uuid=data.get("UUID", ""),
            state=data.get("VMState", ""),
            ostype=data.get("ostype", ""),
            raw=data,
        )

    def start_vm(self, start_type: str, *, timeout_seconds: float) -> CommandResult:
        return self._run(
            ["startvm", self._vm, "--type", start_type],
            timeout_seconds=timeout_seconds,
        )

    def control_vm(
        self, action: str, *, timeout_seconds: float = _CONTROL_TIMEOUT_SECONDS
    ) -> CommandResult:
        return self._run(
            ["controlvm", self._vm, action], timeout_seconds=timeout_seconds
        )

    def guest_run(
        self,
        *,
        guest_executable: str,
        guest_args: Sequence[str],
        username: str,
        password: str,
        domain: Optional[str],
        timeout_seconds: int,
        host_timeout_seconds: float,
    ) -> CommandResult:
        """Run ``VBoxManage guestcontrol <vm> run`` for a guest program.

        The password is supplied to VBoxManage on stdin via ``--passwordfile
        stdin``; it is never placed in argv. ``timeout_seconds`` is forwarded to
        Guest Control, which terminates the guest process when it expires.
        """
        args: List[str] = [
            "guestcontrol",
            self._vm,
            "run",
            "--exe",
            guest_executable,
            "--username",
            username,
            "--passwordfile",
            "stdin",
            "--wait-stdout",
            "--wait-stderr",
            "--timeout",
            str(int(timeout_seconds) * 1000),
        ]
        if domain:
            args.extend(["--domain", domain])
        args.append("--")
        args.extend(guest_args)
        return self._run(
            args,
            timeout_seconds=host_timeout_seconds,
            stdin_text=password,
        )
