"""Toolset modes shared by the MCP servers.

A server started in read mode registers read tools only, so a client connected to it
cannot discover or call a write tool. Write tools are registered only in write mode.
"""

import argparse
from collections.abc import Sequence
from typing import Literal, cast

from mcp.types import ToolAnnotations

ToolsetMode = Literal["read", "write"]
TOOLSET_MODES: tuple[ToolsetMode, ...] = ("read", "write")

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)


def parse_mode(argv: Sequence[str] | None = None) -> ToolsetMode:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=TOOLSET_MODES)
    return cast(ToolsetMode, parser.parse_args(argv).mode)
