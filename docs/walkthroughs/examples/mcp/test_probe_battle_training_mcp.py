"""Offline unit tests for the battle.training MCP registry config and Streamable HTTP probe."""

from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "battle_training_mcp_server.json"
PROBE_PATH = HERE / "probe_battle_training_mcp.py"


def _load_probe_module() -> Any:
    spec = importlib.util.spec_from_file_location("probe_battle_training_mcp", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_battle_training_registry_config_schema_and_tool_partition() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    assert cfg["path"] == "/battle-training"
    assert cfg["proxy_pass_url"] == "https://api.battle.training/mcp"
    assert cfg["supported_transports"] == ["streamable-http"]
    read_only = set(cfg["read_only_tools"])
    write_tools = set(cfg["authenticated_write_tools"])
    assert len(read_only) == 12
    assert len(write_tools) == 9
    assert read_only.isdisjoint(write_tools)


def test_parse_streamable_http_body_handles_json_sse_and_errors() -> None:
    mod = _load_probe_module()
    assert mod.parse_streamable_http_body('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}')["result"] == {"ok": True}
    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"list_ladders"}]}}\n\n'
    assert mod.parse_streamable_http_body(sse)["result"]["tools"][0]["name"] == "list_ladders"
    with pytest.raises(ValueError, match="Empty MCP response body"):
        mod.parse_streamable_http_body("  ")
    with pytest.raises(ValueError, match="No JSON or SSE data frame"):
        mod.parse_streamable_http_body("event: ping\n\n")


def test_probe_propagates_session_and_bearer_token_over_loopback() -> None:
    mod = _load_probe_module()
    seen_sessions: list[str | None] = []
    seen_auth: list[str | None] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            rpc = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_sessions.append(self.headers.get("Mcp-Session-Id"))
            seen_auth.append(self.headers.get("Authorization"))
            method = rpc["method"]

            if method == "initialize":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc["id"],
                        "result": {"serverInfo": {"name": "battle.training", "version": "0.1.0"}},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-bt-99")
                self.end_headers()
                self.wfile.write(body)
                return

            if method == "tools/list":
                frame = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc["id"],
                        "result": {"tools": [{"name": "list_ladders"}, {"name": "get_started"}]},
                    }
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"event: message\ndata: {frame}\n\n".encode())
                return

            if method == "tools/call":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc["id"],
                        "result": {"content": [{"type": "text", "text": '{"ladders":[{"slug":"public"}]}'}]},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return

            body = json.dumps(
                {"jsonrpc": "2.0", "id": rpc["id"], "error": {"code": -32601, "message": "Method not found"}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/mcp"
        probe = mod.BattleTrainingMcpProbe(endpoint, bearer_token="jarvis-test-token")
        summary = probe.probe_readonly()

        assert summary["server_info"] == {"name": "battle.training", "version": "0.1.0"}
        assert summary["tool_count"] == 2
        assert summary["tool_names"] == ["list_ladders", "get_started"]
        assert seen_sessions == [None, "sess-bt-99", "sess-bt-99"]
        assert seen_auth == ["Bearer jarvis-test-token"] * 3

        with pytest.raises(RuntimeError, match="MCP RPC -32601"):
            probe.request("unknown/method")
    finally:
        server.shutdown()
        server.server_close()
