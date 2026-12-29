from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vm_command_mcp.config import (
    DEFAULT_PASSWORD_ENV,
    Config,
    ConfigError,
    load_config,
    password_source,
    resolve_guest_password,
)


def write_json(path: Path, data: object) -> str:
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


class LoadConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def minimal(self, **overrides: object) -> dict:
        data = {
            "vm": "My VM",
            "guest_os": "windows",
            "guest_username": "User",
            "vboxmanage_path": r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe",
        }
        data.update(overrides)
        return data

    def test_minimal_config_gets_documented_defaults(self) -> None:
        path = write_json(self.root / "config.json", self.minimal())
        cfg = load_config(path)
        self.assertEqual(cfg.vm, "My VM")
        self.assertEqual(cfg.guest_os, "windows")
        self.assertEqual(cfg.guest_username, "User")
        self.assertEqual(cfg.guest_domain, None)
        self.assertEqual(cfg.guest_password_env, DEFAULT_PASSWORD_ENV)
        self.assertEqual(cfg.guest_password_file, None)
        self.assertEqual(cfg.default_timeout_seconds, 60)
        self.assertEqual(cfg.max_timeout_seconds, 600)
        self.assertEqual(cfg.start_wait_seconds, 90)
        self.assertEqual(cfg.stop_wait_seconds, 45)
        self.assertEqual(cfg.max_output_chars, 20000)
        self.assertEqual(cfg.host_timeout_grace_seconds, 15)
        self.assertEqual(cfg.output_encoding, "auto")

    def test_guest_os_aliases_are_normalized(self) -> None:
        for raw, expected in (("Windows", "windows"), ("win", "windows"), ("POSIX", "linux"), ("linux", "linux")):
            path = write_json(self.root / "config.json", self.minimal(guest_os=raw))
            self.assertEqual(load_config(path).guest_os, expected)

    def test_example_config_is_valid(self) -> None:
        example = Path(__file__).resolve().parents[1] / "config.example.json"
        raw = json.loads(example.read_text(encoding="utf-8"))
        self.assertEqual(set(raw), set(self.minimal()) | {
            "guest_domain", "guest_password_env", "guest_password_file",
            "default_timeout_seconds", "max_timeout_seconds", "start_wait_seconds",
            "stop_wait_seconds", "max_output_chars", "host_timeout_grace_seconds",
            "output_encoding",
        })
        cfg = load_config(str(example))
        self.assertEqual(cfg.vm, "MyVM")

    def test_utf8_bom_config_is_accepted(self) -> None:
        path = self.root / "bom.json"
        path.write_text(json.dumps(self.minimal()), encoding="utf-8-sig")
        self.assertEqual(load_config(str(path)).vm, "My VM")

    def test_unknown_key_is_rejected(self) -> None:
        path = write_json(self.root / "config.json", self.minimal(guest_password="hunter2"))
        with self.assertRaises(ConfigError) as ctx:
            load_config(path)
        self.assertIn("guest_password", str(ctx.exception))
        self.assertNotIn("hunter2", str(ctx.exception))

    def test_missing_required_keys(self) -> None:
        for key in ("vm", "guest_os", "guest_username"):
            data = self.minimal()
            del data[key]
            path = write_json(self.root / "config.json", data)
            with self.assertRaises(ConfigError) as ctx:
                load_config(path)
            self.assertIn(key, str(ctx.exception))

    def test_vm_name_cannot_look_like_an_option(self) -> None:
        path = write_json(self.root / "config.json", self.minimal(vm="--version"))
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_control_characters_rejected(self) -> None:
        for key in ("vm", "guest_username", "guest_domain", "vboxmanage_path"):
            path = write_json(self.root / "config.json", self.minimal(**{key: "bad\nvalue"}))
            with self.assertRaises(ConfigError) as ctx:
                load_config(path)
            self.assertIn("control characters", str(ctx.exception))

    def test_invalid_guest_os(self) -> None:
        path = write_json(self.root / "config.json", self.minimal(guest_os="macos"))
        with self.assertRaises(ConfigError) as ctx:
            load_config(path)
        self.assertIn("guest_os", str(ctx.exception))

    def test_integer_options_reject_bool_string_and_float(self) -> None:
        for key in (
            "default_timeout_seconds",
            "max_timeout_seconds",
            "start_wait_seconds",
            "stop_wait_seconds",
            "max_output_chars",
            "host_timeout_grace_seconds",
        ):
            for bad in (True, "60", 12.5):
                path = write_json(self.root / "config.json", self.minimal(**{key: bad}))
                with self.assertRaises(ConfigError) as ctx:
                    load_config(path)
                self.assertIn(key, str(ctx.exception))

    def test_integer_ranges(self) -> None:
        cases = {
            "default_timeout_seconds": (0, 3601),
            "max_timeout_seconds": (0, 3601),
            "start_wait_seconds": (-1, 601),
            "stop_wait_seconds": (0, 601),
            "max_output_chars": (99, 2000001),
            "host_timeout_grace_seconds": (0, 301),
        }
        for key, values in cases.items():
            for value in values:
                path = write_json(self.root / "config.json", self.minimal(**{key: value}))
                with self.assertRaises(ConfigError):
                    load_config(path)

    def test_default_timeout_cannot_exceed_max_timeout(self) -> None:
        path = write_json(
            self.root / "config.json",
            self.minimal(default_timeout_seconds=120, max_timeout_seconds=60),
        )
        with self.assertRaises(ConfigError) as ctx:
            load_config(path)
        self.assertIn("default_timeout_seconds", str(ctx.exception))

    def test_password_file_is_resolved_relative_to_config(self) -> None:
        path = write_json(
            self.root / "config.json", self.minimal(guest_password_file="secrets/guest.txt")
        )
        cfg = load_config(path)
        self.assertEqual(Path(cfg.guest_password_file), (self.root / "secrets" / "guest.txt").resolve())

    def test_invalid_json_and_non_object(self) -> None:
        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            load_config(str(bad))
        self.assertIn("not valid JSON", str(ctx.exception))
        arr = self.root / "arr.json"
        arr.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(str(arr))

    def test_missing_file(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_config(str(self.root / "nope.json"))
        self.assertIn("Could not read config file", str(ctx.exception))

    def test_invalid_password_env_name(self) -> None:
        path = write_json(self.root / "config.json", self.minimal(guest_password_env="BAD NAME"))
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_password_env_can_be_disabled(self) -> None:
        path = write_json(
            self.root / "config.json",
            self.minimal(guest_password_env=None, guest_password_file="pw.txt"),
        )
        cfg = load_config(path)
        self.assertIsNone(cfg.guest_password_env)
        self.assertIsNotNone(cfg.guest_password_file)

    def test_invalid_output_encoding(self) -> None:
        path = write_json(self.root / "config.json", self.minimal(output_encoding="no-such-codec"))
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_vboxmanage_autodetect_failure_has_clear_message(self) -> None:
        data = self.minimal()
        del data["vboxmanage_path"]
        path = write_json(self.root / "config.json", data)
        with mock.patch("vm_command_mcp.config.find_vboxmanage", return_value=None):
            with self.assertRaises(ConfigError) as ctx:
                load_config(path)
        self.assertIn("vboxmanage_path", str(ctx.exception))


class PasswordResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cfg(self, **overrides: object) -> Config:
        values = dict(
            vm="vm",
            guest_os="windows",
            guest_username="User",
            vboxmanage_path=r"C:\VBox\VBoxManage.exe",
        )
        values.update(overrides)
        return Config(**values)  # type: ignore[arg-type]

    def test_env_var_is_used(self) -> None:
        cfg = self.cfg(guest_password_env="MY_GUEST_PW")
        self.assertEqual(resolve_guest_password(cfg, {"MY_GUEST_PW": "p@ss word"}), "p@ss word")
        self.assertEqual(password_source(cfg, {"MY_GUEST_PW": "x"}), "environment variable MY_GUEST_PW")

    def test_env_var_takes_precedence_over_file(self) -> None:
        pw_file = self.root / "pw.txt"
        pw_file.write_text("from-file\n", encoding="utf-8")
        cfg = self.cfg(guest_password_env="MY_GUEST_PW", guest_password_file=str(pw_file))
        self.assertEqual(resolve_guest_password(cfg, {"MY_GUEST_PW": "from-env"}), "from-env")

    def test_file_is_fallback_and_only_first_line_is_used(self) -> None:
        pw_file = self.root / "pw.txt"
        pw_file.write_text("\ufefffirst line with spaces  \r\nsecond line\n", encoding="utf-8")
        cfg = self.cfg(guest_password_env="MY_GUEST_PW", guest_password_file=str(pw_file))
        self.assertEqual(
            resolve_guest_password(cfg, {}), "first line with spaces  "
        )
        self.assertEqual(password_source(cfg, {}), "file %s" % pw_file)

    def test_missing_password_is_reported_without_secret(self) -> None:
        cfg = self.cfg(guest_password_env="MY_GUEST_PW")
        with self.assertRaises(ConfigError) as ctx:
            resolve_guest_password(cfg, {})
        self.assertIn("MY_GUEST_PW", str(ctx.exception))
        self.assertIn("not configured", str(ctx.exception))

    def test_missing_password_file(self) -> None:
        missing = self.root / "missing.txt"
        cfg = self.cfg(guest_password_env=None, guest_password_file=str(missing))
        with self.assertRaises(ConfigError) as ctx:
            resolve_guest_password(cfg, {})
        self.assertIn("Could not read guest password file", str(ctx.exception))

    def test_non_utf8_password_file_is_reported_cleanly(self) -> None:
        bad = self.root / "bad-pw.txt"
        bad.write_bytes(b"\xff\xfe\x00secret")
        cfg = self.cfg(guest_password_env=None, guest_password_file=str(bad))
        with self.assertRaises(ConfigError) as ctx:
            resolve_guest_password(cfg, {})
        self.assertIn("not valid UTF-8", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))

    def test_password_with_no_source_configured(self) -> None:
        cfg = self.cfg(guest_password_env=None, guest_password_file=None)
        with self.assertRaises(ConfigError):
            resolve_guest_password(cfg, {})

    def test_too_long_password(self) -> None:
        cfg = self.cfg(guest_password_env="MY_GUEST_PW")
        with self.assertRaises(ConfigError) as ctx:
            resolve_guest_password(cfg, {"MY_GUEST_PW": "x" * 512})
        self.assertIn("too long", str(ctx.exception))
        # 511 ASCII bytes is the maximum accepted.
        self.assertEqual(resolve_guest_password(cfg, {"MY_GUEST_PW": "x" * 511}), "x" * 511)

    def test_control_characters_in_password(self) -> None:
        cfg = self.cfg(guest_password_env="MY_GUEST_PW")
        for bad in ("line1\nline2", "tab\there", "nul\x00byte", "del\x7f"):
            with self.assertRaises(ConfigError) as ctx:
                resolve_guest_password(cfg, {"MY_GUEST_PW": bad})
            self.assertIn("control characters", str(ctx.exception))
            self.assertNotIn("line1", str(ctx.exception))

    def test_empty_password_is_allowed(self) -> None:
        cfg = self.cfg(guest_password_env="MY_GUEST_PW")
        self.assertEqual(resolve_guest_password(cfg, {"MY_GUEST_PW": ""}), "")


if __name__ == "__main__":
    unittest.main()
