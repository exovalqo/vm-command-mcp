"""Command-line entry points for vm-command-mcp (``serve`` and ``doctor``)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Any, Dict, Optional, Sequence

from . import __version__
from .config import (
    ConfigError,
    load_config,
    password_source,
    resolve_guest_password,
)
from .server import LOG as SERVER_LOG, MCPServer, serve_stdio
from .service import VMCommandService
from .vbox import VBoxError, VBoxManage

CLI_LOG = logging.getLogger("vm_command_mcp.cli")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vm-command-mcp",
        description=(
            "MCP server for running shell commands inside one VirtualBox guest "
            "VM via Guest Control (no screenshots, mouse or keyboard automation)."
        ),
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    subparsers = parser.add_subparsers(dest="command")

    serve = subparsers.add_parser("serve", help="Run the MCP server over stdio.")
    serve.add_argument("--config", required=True, help="Path to the JSON config file.")
    serve.add_argument(
        "--log-level",
        default=os.environ.get("VM_COMMAND_MCP_LOG_LEVEL", "WARNING"),
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Log verbosity on stderr (default: WARNING or VM_COMMAND_MCP_LOG_LEVEL).",
    )

    doctor = subparsers.add_parser(
        "doctor",
        help="Check config, VBoxManage, VM registration and credential availability.",
    )
    doctor.add_argument("--config", required=True, help="Path to the JSON config file.")
    return parser


def _cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print("vm-command-mcp: configuration error: %s" % exc, file=sys.stderr)
        return 2
    vbox = VBoxManage(
        config.vboxmanage_path, config.vm, encoding=config.output_encoding
    )
    service = VMCommandService(config, vbox)
    server = MCPServer(service, config)
    CLI_LOG.info("serving MCP over stdio for VM %r", config.vm)
    return serve_stdio(server, sys.stdin.buffer, sys.stdout.buffer)


def _infer_guest_os(ostype: str) -> Optional[str]:
    lowered = ostype.lower()
    if "windows" in lowered:
        return "windows"
    if any(
        keyword in lowered
        for keyword in ("linux", "ubuntu", "debian", "fedora", "centos", "red hat", "oracle", "suse", "arch")
    ):
        return "linux"
    return None


def _cmd_doctor(args: argparse.Namespace) -> int:
    report: Dict[str, Any] = {"ok": False, "config_path": os.path.abspath(args.config)}
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        report["error"] = str(exc)
        print(json.dumps(report, indent=2))
        return 1

    report["config"] = {
        "vm": config.vm,
        "guest_os": config.guest_os,
        "guest_username": config.guest_username,
        "guest_domain": config.guest_domain,
        "vboxmanage_path": config.vboxmanage_path,
        "default_timeout_seconds": config.default_timeout_seconds,
        "max_timeout_seconds": config.max_timeout_seconds,
        "start_wait_seconds": config.start_wait_seconds,
        "stop_wait_seconds": config.stop_wait_seconds,
        "max_output_chars": config.max_output_chars,
        "host_timeout_grace_seconds": config.host_timeout_grace_seconds,
        "output_encoding": config.output_encoding,
    }

    password_report: Dict[str, Any] = {"configured": False}
    source = password_source(config)
    if source:
        password_report["source"] = source
    try:
        resolve_guest_password(config)
        password_report["configured"] = True
    except ConfigError as exc:
        password_report["error"] = str(exc)
    report["password"] = password_report

    vbox = VBoxManage(
        config.vboxmanage_path, config.vm, encoding=config.output_encoding
    )
    vbox_report: Dict[str, Any] = {"ok": False}
    try:
        vbox_report = {"ok": True, "version": vbox.version()}
    except VBoxError as exc:
        vbox_report["error"] = str(exc)
    report["vboxmanage"] = vbox_report

    vm_report: Dict[str, Any] = {"ok": False}
    try:
        info = vbox.show_vm_info()
        vm_report = {
            "ok": True,
            "name": info.name,
            "uuid": info.uuid,
            "state": info.state,
            "running": info.state == "running",
            "ostype": info.ostype,
        }
        inferred = _infer_guest_os(info.ostype)
        if inferred and inferred != config.guest_os:
            vm_report["warning"] = (
                "VM ostype %r looks like %s but guest_os is %r; check the config."
                % (info.ostype, inferred, config.guest_os)
            )
    except VBoxError as exc:
        vm_report["error"] = str(exc)
    report["vm"] = vm_report

    report["ok"] = bool(
        password_report.get("configured") and vbox_report.get("ok") and vm_report.get("ok")
    )
    if report["ok"] and vm_report.get("warning"):
        report["warning"] = vm_report["warning"]
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    parser.print_help()
    return 2
