"""A stdio MCP server for timeout tests.

Run with: python slow_mcp_server.py [--hang] [--sleep SECONDS]

--hang: the process starts but never answers the handshake.
--sleep: list_new_enquiries and get_enquiry (named like the mail server's tools) take
that long before answering.
wait(seconds) blocks for the given time, then answers.
"""

import sys
import time

from mcp.server.fastmcp import FastMCP


def main() -> None:
    if "--hang" in sys.argv:
        # Started, but never reads its input or answers initialize.
        time.sleep(600)
        return
    sleep = float(sys.argv[sys.argv.index("--sleep") + 1]) if "--sleep" in sys.argv else 0.0
    server = FastMCP("slow")

    @server.tool()
    def wait(seconds: float) -> str:
        """Block for the given number of seconds, then answer."""
        time.sleep(seconds)
        return "done"

    @server.tool()
    def list_new_enquiries(max_results: int = 20) -> list[str]:
        """Answer with no message IDs after the configured delay."""
        time.sleep(sleep)
        return []

    @server.tool()
    def get_enquiry(message_id: str) -> str:
        """Answer after the configured delay."""
        time.sleep(sleep)
        return message_id

    server.run("stdio")


if __name__ == "__main__":
    main()
