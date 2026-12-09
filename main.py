"""Entry point.

    python main.py            # speaks MCP over stdio
    mcp dev main.py           # MCP Inspector (needs `mcp[cli]`); finds the `mcp` object below
"""
from install_assistant.server import main, mcp

__all__ = ["mcp", "main"]

if __name__ == "__main__":
    main()
