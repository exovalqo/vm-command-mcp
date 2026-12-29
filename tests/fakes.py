"""Shared test doubles: no test touches a real VM or VirtualBox installation."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence

from vm_command_mcp.config import Config
from vm_command_mcp.vbox import CommandResult, SubprocessExecutor, VBoxManage
from vm_command_mcp.service import VMCommandService

TEST_ENV_NAME = "VM_COMMAND_MCP_TEST_PASSWORD"
TEST_PASSWORD = "s3cret-pass"
FAKE_VBOX = r"C:\Fake\VirtualBox\VBoxManage.exe"


def make_config(**overrides: Any) -> Config:
    values: Dict[str, Any] = dict(
        vm="test-vm",
        guest_os="windows",
        guest_username="Tester",
        vboxmanage_path=FAKE_VBOX,
        guest_domain=None,
        guest_password_env=TEST_ENV_NAME,
        guest_password_file=None,
        default_timeout_seconds=60,
        max_timeout_seconds=600,
        start_wait_seconds=90,
        stop_wait_seconds=45,
        max_output_chars=20000,
        host_timeout_grace_seconds=15,
        output_encoding="auto",
    )
    values.update(overrides)
    return Config(**values)


def make_env(password: str = TEST_PASSWORD) -> Dict[str, str]:
    return {TEST_ENV_NAME: password}


def vm_info_text(
    *,
    name: str = "Test VM",
    uuid: str = "11111111-2222-3333-4444-555555555555",
    state: str = "running",
    ostype: str = "Windows 10 (64-bit)",
) -> str:
    return (
        'name="%s"\n'
        'UUID="%s"\n'
        'ostype="%s"\n'
        'CfgFile="C:\\\\Users\\\\Test\\\\VirtualBox VMs\\\\Test VM\\\\Test VM.vbox"\n'
        'cpus=2\n'
        'memory=4096\n'
        'VMState="%s"\n' % (name, uuid, ostype, state)
    )


class FakeClock:
    """Deterministic monotonic clock; sleep() advances time."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, float(seconds))


class FakeRunner(SubprocessExecutor):
    """Replaces SubprocessExecutor; records calls and delegates to a handler."""

    def __init__(self, handler: Callable[[Dict[str, Any]], CommandResult]) -> None:
        super().__init__()
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: Optional[str] = None,
        timeout_seconds: float = 30.0,
    ) -> CommandResult:
        call: Dict[str, Any] = {
            "argv": list(argv),
            "stdin_text": stdin_text,
            "timeout_seconds": timeout_seconds,
        }
        self.calls.append(call)
        return self._handler(call)


def build_service(
    handler: Callable[[Dict[str, Any]], CommandResult],
    *,
    config: Optional[Config] = None,
    env: Optional[Dict[str, str]] = None,
    clock: Optional[FakeClock] = None,
):
    config = config or make_config()
    clock = clock or FakeClock()
    runner = FakeRunner(handler)
    vbox = VBoxManage(config.vboxmanage_path, config.vm, runner=runner)
    service = VMCommandService(
        config,
        vbox,
        environ=make_env() if env is None else env,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    return service, runner, clock
