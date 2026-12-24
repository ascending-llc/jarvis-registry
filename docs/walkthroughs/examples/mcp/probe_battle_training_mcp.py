"""Streamable HTTP MCP probe for the hosted battle.training server or a Jarvis proxy endpoint."""

from __future__ import annotations

import argparse
import json
import urllib.request
from typing import Any

DEFAULT_ENDPOINT = "https://api.battle.training/mcp"
PROTOCOL_VERSION = "2025-03-26"


def parse_streamable_http_body(raw: str) -> dict[str, Any]:
    """Parse either a plain JSON-RPC body or an SSE ``data:`` event frame."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Empty MCP response body")
    if stripped.startswith("{"):
        return json.loads(stripped)

    frames = [
        line[5:].strip()
        for line in stripped.splitlines()
        if line.startswith("data:") and line[5:].strip() and line[5:].strip() != "[DONE]"
    ]
    if not frames:
        raise ValueError("No JSON or SSE data frame found in MCP response")
    return json.loads(frames[-1])


class BattleTrainingMcpProbe:
    """Zero-dependency Streamable HTTP JSON-RPC 2.0 client with session tracking."""

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        *,
        bearer_token: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.endpoint = endpoint
        self.bearer_token = bearer_token
        self.timeout = timeout
        self.session_id: str | None = None
        self._next_id = 1

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "jarvis-registry-battle-training-probe/1.0",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"

        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params if params is not None else {},
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            raw = resp.read().decode("utf-8")

        parsed = parse_streamable_http_body(raw)
        if "error" in parsed:
            err = parsed["error"]
            raise RuntimeError(f"MCP RPC {err.get('code')}: {err.get('message')}")
        return parsed.get("result", {})

    def probe_readonly(self) -> dict[str, Any]:
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "jarvis-registry-probe", "version": "1.0.0"},
            },
        )
        tools_res = self.request("tools/list", {})
        ladders_res = self.request("tools/call", {"name": "list_ladders", "arguments": {}})
        tools = tools_res.get("tools", [])
        return {
            "endpoint": self.endpoint,
            "server_info": init_res.get("serverInfo"),
            "tool_count": len(tools),
            "tool_names": [t.get("name") for t in tools],
            "ladders_preview": ladders_res,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="Direct or Jarvis proxy MCP URL")
    parser.add_argument("--token", default=None, help="Optional Bearer token")
    args = parser.parse_args(argv)

    result = BattleTrainingMcpProbe(args.endpoint, bearer_token=args.token).probe_readonly()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
