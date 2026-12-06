"""Endpoint rules shared by federation management and provider authentication."""

import re
from urllib.parse import SplitResult, urlsplit

from registry_pkgs.core.exceptions import InternalServerException

_TLS_PORT = r"(?::0*443)?"
_FOUNDRY_AUTHORITY = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.services\.ai\.azure\.com" + _TLS_PORT, re.I | re.ASCII
)
_AGENTCORE_AUTHORITY = re.compile(r"bedrock-agentcore\.[a-z0-9-]+\.amazonaws\.com" + _TLS_PORT, re.I | re.ASCII)
_PROJECT_PATH = re.compile(r"/api/projects/[^/]+/?")


class FoundryHostNotAllowedError(InternalServerException):
    """A request with Foundry credentials targets an unsupported host."""


class AgentCoreHostNotAllowedError(InternalServerException):
    """A request with AgentCore credentials targets an unsupported host."""


def _provider_url(url: str, authority_pattern: re.Pattern[str]) -> SplitResult | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    # Match the entire authority so only the provider DNS name and optional TLS port are accepted.
    if parts.scheme == "https" and url.isprintable() and authority_pattern.fullmatch(parts.netloc):
        return parts
    return None


def validate_foundry_project_endpoint(endpoint: str) -> str:
    endpoint = endpoint.strip()
    parts = _provider_url(endpoint, _FOUNDRY_AUTHORITY)
    if parts is None or not _PROJECT_PATH.fullmatch(parts.path) or "?" in endpoint or "#" in endpoint:
        raise ValueError(
            "providerConfig.projectEndpoint must be https://<account>.services.ai.azure.com/api/projects/<project>"
        )
    return endpoint


def is_foundry_request_url(url: str) -> bool:
    return _provider_url(url, _FOUNDRY_AUTHORITY) is not None


def is_agentcore_runtime_url(url: str) -> bool:
    return _provider_url(url, _AGENTCORE_AUTHORITY) is not None


def _display_host(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return "<invalid>"
    return host if re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "<invalid>"


def require_foundry_request_url(url: str) -> None:
    if not is_foundry_request_url(url):
        raise FoundryHostNotAllowedError(f"Foundry request host is not allowed: {_display_host(url)}")


def require_agentcore_runtime_url(url: str) -> None:
    if not is_agentcore_runtime_url(url):
        raise AgentCoreHostNotAllowedError(f"AgentCore request host is not allowed: {_display_host(url)}")
