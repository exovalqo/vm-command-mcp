"""Configuration loading and guest credential resolution for vm-command-mcp.

The config file never contains the guest password. Passwords are resolved at
call time from an environment variable or a password file on the host, and are
handed to VBoxManage over stdin (``--passwordfile stdin``).
"""

from __future__ import annotations

import codecs
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_PASSWORD_ENV = "VM_COMMAND_MCP_GUEST_PASSWORD"
MAX_PASSWORD_BYTES = 511  # VBoxManage's password reader uses a 512-byte buffer.
MAX_WAIT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 3600

GUEST_OS_ALIASES = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "linux": "linux",
    "posix": "linux",
    "unix": "linux",
}

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ALLOWED_KEYS = frozenset(
    {
        "vm",
        "guest_os",
        "guest_username",
        "guest_domain",
        "guest_password_env",
        "guest_password_file",
        "vboxmanage_path",
        "default_timeout_seconds",
        "max_timeout_seconds",
        "start_wait_seconds",
        "stop_wait_seconds",
        "max_output_chars",
        "host_timeout_grace_seconds",
        "output_encoding",
    }
)


class ConfigError(Exception):
    """Invalid configuration, or a required guest credential is unavailable."""


@dataclass(frozen=True)
class Config:
    vm: str
    guest_os: str
    guest_username: str
    vboxmanage_path: str
    guest_domain: Optional[str] = None
    guest_password_env: Optional[str] = DEFAULT_PASSWORD_ENV
    guest_password_file: Optional[str] = None
    default_timeout_seconds: int = 60
    max_timeout_seconds: int = 600
    start_wait_seconds: int = 90
    stop_wait_seconds: int = 45
    max_output_chars: int = 20000
    host_timeout_grace_seconds: int = 15
    output_encoding: str = "auto"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _string_option(
    raw: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    allow_empty: bool = False,
) -> Optional[str]:
    if key not in raw or raw[key] is None:
        if required:
            raise ConfigError("Missing required config key: '%s'." % key)
        return None
    value = raw[key]
    if not isinstance(value, str):
        raise ConfigError("Config key '%s' must be a string." % key)
    if not allow_empty and not value.strip():
        raise ConfigError("Config key '%s' must not be empty." % key)
    if _has_control_chars(value):
        raise ConfigError("Config key '%s' must not contain control characters." % key)
    return value


def _int_option(
    raw: Mapping[str, Any],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("Config key '%s' must be an integer." % key)
    if value < minimum or value > maximum:
        raise ConfigError(
            "Config key '%s' must be between %d and %d." % (key, minimum, maximum)
        )
    return value


def find_vboxmanage() -> Optional[str]:
    """Locate VBoxManage on PATH or in a standard VirtualBox install location."""
    for name in ("VBoxManage", "VBoxManage.exe"):
        found = shutil.which(name)
        if found:
            return found

    candidates = []
    if os.name == "nt":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(Path(base) / "Oracle" / "VirtualBox" / "VBoxManage.exe")
    else:
        candidates.extend(
            [
                Path("/usr/bin/VBoxManage"),
                Path("/usr/local/bin/VBoxManage"),
                Path("/Applications/VirtualBox.app/Contents/MacOS/VBoxManage"),
            ]
        )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _parse_config(raw: Mapping[str, Any], *, config_dir: Path, source_path: str) -> Config:
    unknown = sorted(set(raw.keys()) - _ALLOWED_KEYS)
    if unknown:
        raise ConfigError(
            "Unknown config key%s: %s. Allowed keys are: %s."
            % (
                "s" if len(unknown) > 1 else "",
                ", ".join("'%s'" % key for key in unknown),
                ", ".join(sorted(_ALLOWED_KEYS)),
            )
        )

    vm = (_string_option(raw, "vm", required=True) or "").strip()
    if vm.startswith("-"):
        raise ConfigError("Config key 'vm' must be a VM name or UUID, not an option.")
    if _has_control_chars(vm):
        raise ConfigError("Config key 'vm' must not contain control characters.")

    raw_os = (_string_option(raw, "guest_os", required=True) or "").strip().lower()
    if raw_os not in GUEST_OS_ALIASES:
        raise ConfigError("Config key 'guest_os' must be 'windows' or 'linux'.")
    guest_os = GUEST_OS_ALIASES[raw_os]

    guest_username = (_string_option(raw, "guest_username", required=True) or "").strip()
    if len(guest_username) > 256:
        raise ConfigError("Config key 'guest_username' must be at most 256 characters.")

    guest_domain = _string_option(raw, "guest_domain")
    if guest_domain is not None:
        guest_domain = guest_domain.strip() or None

    # Password source (the secret itself is never stored in the config file).
    if "guest_password_env" in raw:
        value = raw["guest_password_env"]
        if value is None:
            password_env: Optional[str] = None
        elif isinstance(value, str):
            value = value.strip()
            if not value:
                password_env = None
            elif not _ENV_NAME_RE.match(value):
                raise ConfigError(
                    "Config key 'guest_password_env' must be a valid environment "
                    "variable name (letters, digits, underscore)."
                )
            else:
                password_env = value
        else:
            raise ConfigError("Config key 'guest_password_env' must be a string or null.")
    else:
        password_env = DEFAULT_PASSWORD_ENV

    password_file: Optional[str] = None
    raw_pw_file = raw.get("guest_password_file")
    if raw_pw_file is not None:
        if not isinstance(raw_pw_file, str):
            raise ConfigError("Config key 'guest_password_file' must be a string or null.")
        if _has_control_chars(raw_pw_file):
            raise ConfigError("Config key 'guest_password_file' must not contain control characters.")
        raw_pw_file = raw_pw_file.strip()
        if raw_pw_file:
            expanded = os.path.expandvars(os.path.expanduser(raw_pw_file))
            path = Path(expanded)
            if not path.is_absolute():
                path = config_dir / path
            password_file = str(path.resolve())

    # VBoxManage location.
    raw_vbox = raw.get("vboxmanage_path")
    if raw_vbox is not None:
        if not isinstance(raw_vbox, str) or not raw_vbox.strip():
            raise ConfigError("Config key 'vboxmanage_path' must be a non-empty string or null.")
        if _has_control_chars(raw_vbox):
            raise ConfigError("Config key 'vboxmanage_path' must not contain control characters.")
        vboxmanage_path = os.path.expandvars(os.path.expanduser(raw_vbox.strip()))
    else:
        found = find_vboxmanage()
        if not found:
            raise ConfigError(
                "Could not find VBoxManage. Install VirtualBox or set "
                "'vboxmanage_path' in the config file."
            )
        vboxmanage_path = found

    max_timeout = _int_option(
        raw, "max_timeout_seconds", 600, minimum=1, maximum=MAX_TIMEOUT_SECONDS
    )
    default_timeout = _int_option(
        raw, "default_timeout_seconds", 60, minimum=1, maximum=MAX_TIMEOUT_SECONDS
    )
    if default_timeout > max_timeout:
        raise ConfigError(
            "Config key 'default_timeout_seconds' (%d) must not exceed "
            "'max_timeout_seconds' (%d)." % (default_timeout, max_timeout)
        )
    start_wait = _int_option(raw, "start_wait_seconds", 90, minimum=0, maximum=MAX_WAIT_SECONDS)
    stop_wait = _int_option(raw, "stop_wait_seconds", 45, minimum=1, maximum=MAX_WAIT_SECONDS)
    max_output_chars = _int_option(
        raw, "max_output_chars", 20000, minimum=100, maximum=2000000
    )
    host_timeout_grace = _int_option(
        raw, "host_timeout_grace_seconds", 15, minimum=1, maximum=300
    )

    encoding = raw.get("output_encoding", "auto")
    if not isinstance(encoding, str) or not encoding.strip():
        raise ConfigError("Config key 'output_encoding' must be 'auto' or a text encoding name.")
    encoding = encoding.strip()
    if encoding.lower() != "auto":
        try:
            codecs.lookup(encoding)
        except LookupError:
            raise ConfigError(
                "Config key 'output_encoding' is not a known text encoding: '%s'." % encoding
            )

    return Config(
        vm=vm,
        guest_os=guest_os,
        guest_username=guest_username,
        vboxmanage_path=vboxmanage_path,
        guest_domain=guest_domain,
        guest_password_env=password_env,
        guest_password_file=password_file,
        default_timeout_seconds=default_timeout,
        max_timeout_seconds=max_timeout,
        start_wait_seconds=start_wait,
        stop_wait_seconds=stop_wait,
        max_output_chars=max_output_chars,
        host_timeout_grace_seconds=host_timeout_grace,
        output_encoding=encoding,
    )


def load_config(path: str) -> Config:
    """Load and validate a JSON config file."""
    config_path = Path(path).expanduser()
    try:
        text = config_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(
            "Could not read config file '%s': %s" % (config_path, exc.strerror or exc)
        ) from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            "Config file '%s' is not valid JSON: %s (line %d, column %d)."
            % (config_path, exc.msg, exc.lineno, exc.colno)
        ) from exc
    if not isinstance(raw, dict):
        raise ConfigError("Config file '%s' must contain a JSON object." % config_path)
    config = _parse_config(
        raw, config_dir=config_path.resolve().parent, source_path=str(config_path)
    )
    return config


def resolve_guest_password(
    config: Config, environ: Optional[Mapping[str, str]] = None
) -> str:
    """Return the guest password from the configured env var or password file.

    Precedence: environment variable (if set), then password file. Only the
    first line of the password file is used, without its line ending.
    """
    env = os.environ if environ is None else environ
    password: Optional[str] = None

    if config.guest_password_env and config.guest_password_env in env:
        password = env[config.guest_password_env]
    elif config.guest_password_file:
        path = Path(config.guest_password_file)
        try:
            data = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            raise ConfigError(
                "Could not read guest password file '%s': it is not valid UTF-8 text."
                % (path,)
            )
        except OSError as exc:
            raise ConfigError(
                "Could not read guest password file '%s': %s" % (path, exc.strerror or exc)
            ) from exc
        password = data.split("\n", 1)[0].rstrip("\r")
    else:
        hints = []
        if config.guest_password_env:
            hints.append("set environment variable '%s'" % config.guest_password_env)
        if config.guest_password_file:
            hints.append("create the password file '%s'" % config.guest_password_file)
        if config.guest_password_env is None and config.guest_password_file is None:
            message = (
                "Guest password is not configured: set 'guest_password_env' or "
                "'guest_password_file' in the config file."
            )
        else:
            message = "Guest password is not configured: %s." % " or ".join(hints)
        raise ConfigError(message)

    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ConfigError(
            "Guest password is too long: VBoxManage's password reader accepts at "
            "most %d bytes." % MAX_PASSWORD_BYTES
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in password):
        raise ConfigError(
            "Guest password contains control characters (newlines, tabs, etc.), "
            "which VBoxManage's password reader cannot handle."
        )
    return password


def password_source(config: Config, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Describe where the password would come from, without revealing it."""
    env = os.environ if environ is None else environ
    if config.guest_password_env and config.guest_password_env in env:
        return "environment variable %s" % config.guest_password_env
    if config.guest_password_file:
        return "file %s" % config.guest_password_file
    return None
