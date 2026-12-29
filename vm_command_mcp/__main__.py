"""Allow ``python -m vm_command_mcp ...``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
