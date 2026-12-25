from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
from agno.agent import Agent
from agno.models.base import Model
from agno.tools.mcp import MCPTools
from agno.tools.mcp.params import StreamableHTTPClientParams
from agno.workflow import StepInput, StepOutput
from agno.workflow.step import StepExecutor
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

from registry_pkgs.core.agentcore_jwt import parse_agentcore_runtime_access, sign_agentcore_jwt
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import guarded_httpx2_client
from registry_pkgs.federation.provider_endpoints import require_agentcore_runtime_url
from registry_pkgs.models.enums import AgentCoreRuntimeAccessMode
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.telemetry.trace_propagation import inject_trace_context
from registry_pkgs.telemetry.workflow_metrics import record_llm_usage, record_tool_calls
from registry_pkgs.types import UserContextDict
from registry_pkgs.workflows.helpers import build_prompt
from registry_pkgs.workflows.types import WorkflowConfigError

logger = logging.getLogger(__name__)

# Per-request read timeout on the workflow MCP session, matching agno ``MCPTools``' default
# ``timeout_seconds`` that bounded each request before the executor built its own session.
MCP_REQUEST_TIMEOUT_SECONDS = 10.0

McpHeadersProvider = Callable[[ExtendedMCPServer, UserContextDict | None], Awaitable[dict[str, str]]]


class McpExecutorError(RuntimeError):
    """A workflow MCP step failed. The message names the server and the underlying cause."""


def _sole_leaf_exception(exc: BaseException) -> BaseException:
    """Unwrap exception groups that hold a single exception.

    The MCP transport and ``ClientSession`` run anyio task groups, which wrap an exception raised in
    their body in (nested) ``ExceptionGroup``s, hiding the real cause.
    """
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def _get_target_url(server: ExtendedMCPServer) -> str:
    """Return the downstream MCP server URL stored in server config."""
    config = server.config or {}
    url = config.get("url")
    if url is None:
        raise WorkflowConfigError(f"Server URL is not configured for server '{server.serverName}'")
    return url


def _raise_if_agent_failed(response: Any) -> None:
    status = getattr(response, "status", None)
    status_value = getattr(status, "value", status)
    if str(status_value).lower() in {"error", "failed", "cancelled"}:
        content = getattr(response, "content", None)
        raise RuntimeError(str(content or f"Agent returned status {status_value}"))

    content = getattr(response, "content", None)
    if isinstance(content, str) and "unable to locate credentials" in content.lower():
        raise RuntimeError(content)


async def _execute_mcp_agent(
    *,
    server: ExtendedMCPServer,
    mcp_tools: MCPTools,
    agent: Agent,
    llm: Model,
    prompt: str,
    target_url: str,
) -> StepOutput:
    """Run the shared MCP connect/agent/error lifecycle for either auth strategy."""
    logger.debug("  → calling MCP server %r  url=%s  prompt=%r", server.serverName, target_url, prompt[:120])
    try:
        await mcp_tools.connect(force=not mcp_tools.initialized and getattr(mcp_tools, "session", None) is None)
        if not mcp_tools.initialized:
            raise RuntimeError(f"Failed to initialize MCP toolkit at {target_url}")

        response = await agent.arun(prompt)
        if getattr(response, "tools", None):
            try:
                record_tool_calls(server.serverName, response.tools)
            except Exception:
                logger.exception("Failed to record tool call metrics for %r", server.serverName)
        # Before the status check: a run that failed after reaching the model still used its tokens.
        try:
            record_llm_usage(
                getattr(response, "metrics", None), agent_type="mcp", executor_key=server.serverName, model=llm
            )
        except Exception:
            logger.exception("Failed to record LLM usage for %r", server.serverName)

        _raise_if_agent_failed(response)

        content = response.content or ""
        logger.debug("  ← MCP server %r responded: %r", server.serverName, content[:200])
        return StepOutput(content=content)
    except Exception as exc:
        logger.exception("MCP executor %r failed", server.serverName)
        raise McpExecutorError(f"MCP executor {server.serverName!r} failed: {exc}") from exc


def make_mcp_executor(
    mcp_server: ExtendedMCPServer,
    *,
    llm: Model,
    auth_context: UserContextDict | None,
    jwt_config: JwtSigningConfig,
    mcp_headers_provider: McpHeadersProvider | None,
) -> StepExecutor:
    """Wrap an MCP server as a workflow executor via a direct downstream call.

    Args:
        mcp_server:           Active ``ExtendedMCPServer`` document from MongoDB.
        llm:                  agno-compatible model used by the inner Agent.
        auth_context:         Triggering user's auth context; required for
                              manually-registered (OAuth/apiKey) servers.
        jwt_config:           JWT signing config used for AgentCore-federated
                              servers to self-sign a runtime JWT.
        mcp_headers_provider: Async callable that builds authenticated headers
                              for manually-registered servers.

    Returns:
        An async callable that accepts ``(StepInput, session_state)`` and
        returns a ``StepOutput``.

    Raises:
        WorkflowConfigError: When a manually-registered server is invoked
            without an auth context.
    """
    description = mcp_server.config.get("description", "")
    runtime_access = mcp_server.config.get("runtimeAccess")

    if runtime_access:
        access_config = parse_agentcore_runtime_access(runtime_access)
        if access_config.mode == AgentCoreRuntimeAccessMode.IAM:
            raise NotImplementedError(
                f"IAM authentication is not supported for MCP workflow server {mcp_server.serverName!r}"
            )
        if access_config.mode != AgentCoreRuntimeAccessMode.JWT or access_config.jwt is None:
            raise WorkflowConfigError(
                f"Invalid AgentCore JWT runtimeAccess configuration for MCP server {mcp_server.serverName!r}"
            )

        target_url = _get_target_url(mcp_server)
        require_agentcore_runtime_url(target_url)

        # Case 1: AgentCore-federated server — sign a self-issued JWT synchronously
        # inside agno's header_provider callback.
        def _header_provider() -> dict[str, str]:
            token = sign_agentcore_jwt(
                access_config.jwt,
                subject=jwt_config.registry_app_name,
                signing=jwt_config,
                server_id=str(mcp_server.id),
            )
            # Relies on ambient workflow_run_id/node_id/attempt baggage that with_control
            # attached around this executor() call; no tool_name here (one call is a whole
            # agent run that may invoke multiple downstream tools).
            return inject_trace_context({"Authorization": f"Bearer {token}"})

        async def executor(step_input: StepInput, session_state: dict[str, Any] | None = None) -> StepOutput:
            prompt = build_prompt(step_input)
            mcp_tools = MCPTools(
                transport="streamable-http",
                server_params=StreamableHTTPClientParams(url=target_url),
                header_provider=_header_provider,
                refresh_connection=False,
            )
            agent = Agent(
                model=llm,
                tools=[mcp_tools],
                name=f"{mcp_server.serverName}-agent",
                description=description,
            )
            return await _execute_mcp_agent(
                server=mcp_server,
                mcp_tools=mcp_tools,
                agent=agent,
                llm=llm,
                prompt=prompt,
                target_url=target_url,
            )

    else:
        # Case 2: manually-registered server (OAuth/apiKey/etc) — build headers
        # fresh inside each step executor call.
        async def executor(step_input: StepInput, session_state: dict[str, Any] | None = None) -> StepOutput:
            if auth_context is None:
                raise WorkflowConfigError(
                    f"No auth context available to call MCP server {mcp_server.serverName!r} "
                    "(script-driven run or missing triggering identity)"
                )
            if mcp_headers_provider is None:
                raise WorkflowConfigError(f"No headers provider configured for MCP server {mcp_server.serverName!r}")

            prompt = build_prompt(step_input)
            target_url = _get_target_url(mcp_server)
            headers = await mcp_headers_provider(mcp_server, auth_context)
            headers = inject_trace_context(headers)
            try:
                async with guarded_httpx2_client(
                    headers=headers,
                    timeout=httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
                ) as http_client:
                    async with streamable_http_client(target_url, http_client=http_client) as (
                        read_stream,
                        write_stream,
                    ):
                        async with ClientSession(
                            read_stream,
                            write_stream,
                            read_timeout_seconds=MCP_REQUEST_TIMEOUT_SECONDS,
                        ) as session:
                            mcp_tools = MCPTools(session=session)
                            agent = Agent(
                                model=llm,
                                tools=[mcp_tools],
                                name=f"{mcp_server.serverName}-agent",
                                description=description,
                            )
                            return await _execute_mcp_agent(
                                server=mcp_server,
                                mcp_tools=mcp_tools,
                                agent=agent,
                                llm=llm,
                                prompt=prompt,
                                target_url=target_url,
                            )
            except Exception as exc:
                cause = _sole_leaf_exception(exc)
                if isinstance(cause, McpExecutorError):
                    # Already logged and described by _execute_mcp_agent.
                    raise cause from cause.__cause__
                logger.exception("MCP executor %r failed", mcp_server.serverName)
                raise McpExecutorError(f"MCP executor {mcp_server.serverName!r} failed: {cause}") from exc

    executor.__name__ = f"{mcp_server.serverName}_mcp_executor"
    return executor
