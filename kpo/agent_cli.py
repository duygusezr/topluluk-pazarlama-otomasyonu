"""The local AI command-line program the agent runs, and the prefix of its Chrome browser tools.

These are the program's own names: they are fixed by the program and cannot be renamed here."""
from __future__ import annotations

import shutil
from pathlib import Path

CLI_NAME = "claude"
CHROME_TOOLS = f"mcp__{CLI_NAME}-in-chrome"
PAID_KEY_ENV = "ANTHROPIC_API_KEY"  # if set, the program bills a paid API: never run then


def find_cli(path: str = "") -> str | None:
    found = shutil.which(path or CLI_NAME)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / f"{CLI_NAME}.exe"
    return str(fallback) if fallback.exists() else None
