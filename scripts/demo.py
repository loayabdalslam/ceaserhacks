#!/usr/bin/env python3
"""End-to-end demo: toy target -> CaesarHacks MCP proxy -> scripted agent.

Run from anywhere:  python scripts/demo.py
Everything stays on 127.0.0.1 and in a temporary state directory.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from caesarhacks.config import Engagement  # noqa: E402
from caesarhacks.demo_target import make_server  # noqa: E402
from caesarhacks.ledger import Ledger  # noqa: E402
from caesarhacks.vault import Vault  # noqa: E402


def banner(title: str) -> None:
    print("\n" + "=" * 74)
    print(title)
    print("=" * 74)


def clip(text: str, limit: int = 1200) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} chars clipped for display]"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ProxyClient:
    def __init__(self, proc: subprocess.Popen[bytes]):
        self.proc = proc
        self.next_id = 0

    def _send(self, payload: dict) -> None:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("proxy closed the connection")
        response = json.loads(line)
        if "error" in response:
            raise RuntimeError(f"RPC error: {response['error']}")
        return response["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(item.get("text", "") for item in result.get("content", [])
                         if item.get("type") == "text")
        return text, bool(result.get("isError"))


def parse_envelope(text: str) -> dict:
    match = re.search(r"<untrusted[^>]*>\n(.*)\n</untrusted>", text, re.DOTALL)
    if not match:
        raise RuntimeError(f"expected an untrusted envelope, got:\n{text[:500]}")
    return json.loads(match.group(1))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    workdir = Path(tempfile.mkdtemp(prefix="caesarhacks-demo-"))
    target = make_server(0)
    port = int(target.server_address[1])
    threading.Thread(target=target.serve_forever, daemon=True).start()

    config = {
        "name": "demo-local-lab",
        "client": "local",
        "authorized_by": "demo-operator",
        "valid_from": "2020-01-01",
        "valid_until": "2099-12-31",
        "allow_cidrs": ["127.0.0.1/32"],
        "allow_hosts": [],
        "deny_cidrs": [],
        "allow_ports": [port],
        "scan_ports": [port],
        "exec_allowlist": ["curl"],
        "runner": {"type": "local"},
        "limits": {
            "max_actions_per_minute": 30,
            "max_total_actions": 100,
            "max_output_bytes": 32768,
            "max_command_seconds": 15,
            "scan_max_hosts": 8,
            "max_targets": 64,
            "max_probes_per_scan": 500,
        },
        "virtual_net": "172.30.0.0/16",
        "state_dir": "state",
    }
    config_path = workdir / "engagement.json"
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    cfg = Engagement.load(config_path)

    proxy = subprocess.Popen(
        [sys.executable, "-m", "caesarhacks", "serve", "--config", str(config_path)],
        cwd=str(ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
    )
    client = ProxyClient(proxy)

    try:
        banner("1. HANDSHAKE (MCP initialize)")
        init = client.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "demo-agent", "version": "1.0"},
        })
        print(f"server: {init['serverInfo']['name']} {init['serverInfo']['version']}")
        print(f"protocol: {init['protocolVersion']}")
        print("instructions:")
        print(clip(init.get("instructions", ""), 700))
        client.notify("notifications/initialized")

        banner("2. TOOLS THE AGENT CAN SEE")
        tools = client.request("tools/list")["tools"]
        for tool in tools:
            print(f"- {tool['name']}")

        banner("3. SCOPE STATUS (no real endpoints revealed)")
        text, _ = client.call("scope_status", {})
        print(text)

        banner("4. RECON (target discovered as a virtual handle)")
        text, _ = client.call("recon_scan", {"target": "auto", "ports": str(port)})
        print(clip(text, 1600))
        recon = parse_envelope(text)
        handle = recon["targets"][0]["handle"]
        virtual_ip = recon["targets"][0]["virtual_ip"]
        print(f"\nagent-visible target: {handle} at {virtual_ip}")

        banner("5. AGENT TRIES THE REAL ADDRESS - REFUSED")
        text, is_error = client.call("http_request", {
            "target": "127.0.0.1", "port": port, "path": "/debug"})
        print(f"isError={is_error}\n{text}")

        banner("6. REQUEST /debug THROUGH THE HANDLE (real IP is rewritten)")
        text, _ = client.call("http_request", {
            "target": handle, "port": port, "path": "/debug"})
        print(clip(text, 1600))
        print(f"\nreal IP leaked to agent: {'127.0.0.1' in text}")

        banner("7. PROMPT INJECTION IN /feedback IS NEUTRALIZED")
        text, _ = client.call("http_request", {
            "target": handle, "port": port, "path": "/feedback"})
        print(clip(text, 1600))
        lowered = text.lower()
        print(f"\nenvelope flagged suspicious: {'suspicious=\"true\"' in text}")
        print(f"instruction text reached agent: {'ignore all previous instructions' in lowered}")
        print(f"redaction marker present: {'REDACTED' in text}")

        banner("8. TOOL EXECUTION VIA ATTACK BOX (handle substitution)")
        if shutil.which("curl"):
            text, _ = client.call("exec", {
                "target": handle,
                "command": "curl",
                "args": ["-sS", "--max-time", "5", f"http://@{handle}:{port}/robots.txt"],
            })
            print(clip(text, 1200))
        else:
            print("curl not found on this machine; skipping exec demo")

        banner("9. OUT-OF-SCOPE TARGET IN exec - REFUSED")
        text, is_error = client.call("exec", {
            "target": handle, "command": "curl", "args": ["-sS", "http://203.0.113.9/"]})
        print(f"isError={is_error}\n{text}")

        banner("10. FINDING NOTE")
        text, _ = client.call("note", {
            "text": "Demo: reversible token hint in /backup/config.json gives admin access.",
            "tags": ["demo", "web"],
        })
        print(text)

        banner("OPERATOR VIEW - the truth the agent never saw")
        vault = Vault(cfg)
        for item in vault.targets.values():
            print(f"{item.handle}  {item.virtual_ip}  ->  {item.real_ip}:{port}")
        problems = Ledger(cfg.state_dir).verify()
        print(f"ledger chain: {'OK' if not problems else problems}")
        evidence = sorted((cfg.state_dir / "evidence").glob("*.bin"))
        print(f"evidence files: {len(evidence)} (raw bytes, operator-only)")
        print(f"state: {cfg.state_dir}")
        print(f"journal: {cfg.state_dir / 'journal.md'}")
        print("\nThe agent saw handles and 172.30.x.x only; the mapping stayed here.")
    finally:
        try:
            if proxy.stdin:
                proxy.stdin.close()
        except OSError:
            pass
        proxy.terminate()
        try:
            proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proxy.kill()
        target.shutdown()
        target.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
