from __future__ import annotations

import json
import sys
from typing import BinaryIO, TextIO

from .server import MCPServer


def serve_stdio(server: MCPServer, stdin: BinaryIO | None = None,
                stdout: BinaryIO | None = None,
                stderr: TextIO | None = None) -> None:
    """Newline-delimited JSON-RPC over stdio (MCP local transport).

    stdout carries protocol frames only; logs go to stderr.
    """
    inp = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    err = stderr if stderr is not None else sys.stderr
    while True:
        try:
            line = inp.readline()
        except KeyboardInterrupt:
            break
        if not line:
            break
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"jsonrpc": "2.0", "id": None,
                       "error": {"code": -32700, "message": "Parse error"}}
        else:
            payload = server.handle_message(message)
            if payload is None:
                continue
        out.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        out.flush()
    print("[caesarhacks] transport closed", file=err)
