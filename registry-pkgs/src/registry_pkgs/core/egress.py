"""Configurable outbound network policy for user-steerable HTTP requests.

Enforces three layers of defence:
1. Connect-time enforcement via ``GuardedNetworkBackend`` wrapped around the
   httpcore/httpcore2 network backend. Every TCP connection (including every
   redirect hop) resolves the destination host, validates every returned IP
   against the active ``EgressPolicy``, and connects directly to a checked IP
   literal so DNS rebinding cannot bypass the check.
2. Save-time / probe-time validation via ``validate_egress_url`` so API routes
   can return a clear 400 error without leaking resolved IP addresses.
3. Per-call clients isolate downstream cookies and constrain redirects to the
   configured origin for user-registered endpoints.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpcore
import httpcore2
import httpx2

from registry_pkgs.core import a2a_http

logger = logging.getLogger(__name__)

IPNetwork = IPv4Network | IPv6Network
IPAddress = IPv4Address | IPv6Address

# Networks that are never allowed regardless of configuration. IPv4 addresses
# embedded in IPv6 (``::ffff:0:0/96`` IPv4-mapped and ``64:ff9b::/96`` NAT64) are
# unwrapped before every check, so these IPv4 ranges also cover their IPv6 forms.
ALWAYS_DENIED_NETWORKS: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)

# IPv6 prefixes whose addresses carry an IPv4 address in their low 32 bits.
# Addresses inside them are checked as that IPv4 address, so allowlist CIDRs
# inside them could never match and are rejected at startup.
_IPV4_MAPPED_NETWORK = IPv6Network("::ffff:0:0/96")
_NAT64_WELL_KNOWN_NETWORK = IPv6Network("64:ff9b::/96")
_IPV4_EMBEDDING_NETWORKS: tuple[IPv6Network, ...] = (_IPV4_MAPPED_NETWORK, _NAT64_WELL_KNOWN_NETWORK)
_IPV4_ADDRESS_MASK = 0xFFFFFFFF

# The NAT64 local-use prefix (RFC 8215) may embed IPv4 addresses at varying bit
# offsets, so they can't be unwrapped. Python 3.12 still reports its addresses as
# ``is_global == True``, so it is denied unless explicitly allowlisted.
DEFAULT_DENIED_NETWORKS: tuple[IPNetwork, ...] = (ipaddress.ip_network("64:ff9b:1::/48"),)

_CONNECT_DENIED_MESSAGE = "Destination address is not allowed by the egress policy"

_MSG_BAD_SCHEME = "URL is not allowed: the scheme must be http or https"
_MSG_NO_HOST = "URL is not allowed: it has no host"
_MSG_USERINFO = "URL is not allowed: credentials in the URL are not supported"
_MSG_UNRESOLVED = "URL is not allowed: its host could not be resolved"
_MSG_BLOCKED_ADDRESS = "URL is not allowed: its host resolves to a blocked network address"
_MSG_REDIRECT_REFUSED = "Downstream redirect refused"
_MSG_TOO_MANY_REDIRECTS = "Exceeded maximum allowed redirects."

# Upper bound on the DNS lookup in ``validate_egress_url``, which runs before API
# requests (server create, probes, OAuth discovery) start their own HTTP timeouts.
VALIDATE_DNS_TIMEOUT_SECONDS = 5.0

# Client kwargs that httpx/httpx2 ignore once a custom transport is supplied and
# therefore must be forwarded to the transport constructor instead.
_TRANSPORT_ONLY_KWARGS = ("verify", "cert", "http1", "http2", "retries", "local_address", "uds", "proxy")


class EgressDeniedError(ValueError):
    """Raised when an outbound URL or resolved address is denied by the egress policy."""


def _parse_and_unwrap_ip(address: str) -> IPAddress:
    # Strip any IPv6 zone identifier (e.g. "fe80::1%en0") before network checks.
    clean = address.split("%", 1)[0]
    ip = ipaddress.ip_address(clean)
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64_WELL_KNOWN_NETWORK:
            # Check the IPv4 destination behind the NAT64 translator, not the IPv6 address.
            return IPv4Address(int(ip) & _IPV4_ADDRESS_MASK)
    return ip


def _in_networks(ip: IPAddress, networks: Iterable[IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


@dataclass(frozen=True)
class EgressPolicy:
    """Immutable outbound network policy."""

    allowed_networks: tuple[IPNetwork, ...] = ()
    allowed_hosts: frozenset[str] = frozenset()

    @classmethod
    def from_settings(cls, cidrs: list[str], hosts: list[str]) -> EgressPolicy:
        """Build an ``EgressPolicy`` from configured CIDR and hostname allowlists.

        Raises ``ValueError`` if any CIDR fails to parse, is written in an
        IPv6 form of IPv4 addresses (IPv4-mapped or NAT64), or overlaps
        ``ALWAYS_DENIED_NETWORKS``.
        """
        parsed_networks: list[IPNetwork] = []
        for raw_cidr in cidrs:
            cidr = raw_cidr.strip()
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid egress allowed CIDR {raw_cidr!r}: {exc}") from exc
            if isinstance(net, IPv6Network):
                for embedding in _IPV4_EMBEDDING_NETWORKS:
                    if net.overlaps(embedding):
                        raise ValueError(
                            f"Egress allowed CIDR {raw_cidr!r} overlaps {embedding}, whose addresses are checked "
                            "as the IPv4 address they embed; list the IPv4 CIDR instead"
                        )
            for denied in ALWAYS_DENIED_NETWORKS:
                if net.version == denied.version and net.overlaps(denied):
                    raise ValueError(f"Egress allowed CIDR {raw_cidr!r} overlaps always-denied network {denied}")
            parsed_networks.append(net)

        normalized_hosts: set[str] = set()
        for raw_host in hosts:
            host = raw_host.strip().lower().rstrip(".")
            if not host:
                continue
            if any(ch in host for ch in ("://", "/", ":", "@")) or any(ch.isspace() for ch in host):
                raise ValueError(
                    f"Invalid egress allowed host {raw_host!r}: expected a hostname or '*.suffix' without scheme, port, or path"
                )
            if "*" in host:
                if not host.startswith("*.") or len(host) <= 2 or "*" in host[2:]:
                    raise ValueError(
                        f"Invalid egress allowed host {raw_host!r}: wildcards must use the '*.suffix' form"
                    )
            normalized_hosts.add(host)

        return cls(
            allowed_networks=tuple(parsed_networks),
            allowed_hosts=frozenset(normalized_hosts),
        )

    def _host_matches(self, host: str) -> bool:
        normalized = host.strip().lower().rstrip(".")
        if not normalized:
            return False
        if normalized in self.allowed_hosts:
            return True
        for entry in self.allowed_hosts:
            if entry.startswith("*.") and len(entry) > 2:
                suffix = entry[1:]  # ".suffix"
                if normalized.endswith(suffix) and len(normalized) > len(suffix):
                    return True
        return False

    def check_address(self, address: str, host: str) -> None:
        """Validate a single resolved IP address for ``host``.

        Raises ``EgressDeniedError`` if the address is not permitted.
        """
        try:
            ip = _parse_and_unwrap_ip(address)
        except ValueError as exc:
            raise EgressDeniedError(f"Invalid IP address: {address!r}") from exc

        if _in_networks(ip, ALWAYS_DENIED_NETWORKS):
            raise EgressDeniedError(_CONNECT_DENIED_MESSAGE)

        if ip.is_global and not _in_networks(ip, DEFAULT_DENIED_NETWORKS):
            return

        if _in_networks(ip, self.allowed_networks):
            return

        if self._host_matches(host):
            return

        raise EgressDeniedError(_CONNECT_DENIED_MESSAGE)


# Fail-closed default before startup configuration runs.
_egress_policy: EgressPolicy = EgressPolicy()


def configure_egress_policy(policy: EgressPolicy) -> None:
    """Set the process-wide egress policy."""
    global _egress_policy
    _egress_policy = policy


def get_egress_policy() -> EgressPolicy:
    """Return the active process-wide egress policy (fails closed if unconfigured)."""
    return _egress_policy


class GuardedNetworkBackend:
    """httpcore/httpcore2 network backend wrapper that enforces ``EgressPolicy``."""

    def __init__(
        self,
        inner: Any,
        *,
        connect_error_cls: type[Exception],
        connect_timeout_cls: type[Exception] | None = None,
    ) -> None:
        self._inner = inner
        self._connect_error_cls = connect_error_cls
        self._connect_timeout_cls = connect_timeout_cls or connect_error_cls

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> Any:
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        try:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._connect_timeout_cls(f"Timed out resolving host {host!r}")
                with anyio.fail_after(remaining):
                    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            else:
                infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except TimeoutError as exc:
            raise self._connect_timeout_cls(f"Timed out resolving host {host!r}") from exc
        except OSError as exc:
            raise self._connect_error_cls(str(exc)) from exc

        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if not addresses:
            raise self._connect_error_cls(f"Could not resolve host {host!r}")

        policy = get_egress_policy()
        for addr in addresses:
            try:
                policy.check_address(addr, host)
            except EgressDeniedError as exc:
                logger.warning(
                    "Egress policy denied connection to host=%r port=%r address=%r",
                    host,
                    port,
                    addr,
                )
                raise self._connect_error_cls(_CONNECT_DENIED_MESSAGE) from exc

        last_exc: Exception | None = None
        for addr in addresses:
            attempt_timeout = timeout
            if deadline is not None:
                attempt_timeout = deadline - time.monotonic()
                if attempt_timeout <= 0:
                    if last_exc is not None:
                        raise last_exc
                    raise self._connect_timeout_cls(f"Timed out connecting to host {host!r}")
            try:
                return await self._inner.connect_tcp(
                    addr,
                    port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc

        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> Any:
        logger.warning("Egress policy denied unix socket connection to path=%r", path)
        raise self._connect_error_cls(_CONNECT_DENIED_MESSAGE)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _reject_proxy_kwarg(transport_kwargs: dict[str, Any]) -> None:
    if transport_kwargs.pop("proxy", None) is not None:
        raise ValueError("Outbound proxy is not supported on guarded transports")


def guarded_httpx2_transport(**transport_kwargs: Any) -> httpx2.AsyncHTTPTransport:
    """Create an ``httpx2.AsyncHTTPTransport`` guarded by ``GuardedNetworkBackend``."""
    _reject_proxy_kwarg(transport_kwargs)
    transport_kwargs["trust_env"] = False
    transport = httpx2.AsyncHTTPTransport(**transport_kwargs)
    transport._pool._network_backend = GuardedNetworkBackend(
        transport._pool._network_backend,
        connect_error_cls=httpcore2.ConnectError,
        connect_timeout_cls=httpcore2.ConnectTimeout,
    )
    return transport


def guarded_a2a_transport(**transport_kwargs: Any) -> a2a_http.AsyncHTTPTransport:
    """Create a classic ``a2a_http.AsyncHTTPTransport`` guarded by ``GuardedNetworkBackend``."""
    _reject_proxy_kwarg(transport_kwargs)
    transport_kwargs["trust_env"] = False
    transport = a2a_http.AsyncHTTPTransport(**transport_kwargs)
    transport._pool._network_backend = GuardedNetworkBackend(
        transport._pool._network_backend,
        connect_error_cls=httpcore.ConnectError,
        connect_timeout_cls=httpcore.ConnectTimeout,
    )
    return transport


class SharedTransport(httpx2.AsyncBaseTransport):
    """A borrowed transport: per-call clients close themselves, the container owns the pool."""

    def __init__(self, transport: httpx2.AsyncBaseTransport) -> None:
        self.transport = transport

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.transport.handle_async_request(request)

    async def aclose(self) -> None:
        pass


class SharedA2ATransport(a2a_http.AsyncBaseTransport):
    """Classic httpx counterpart of SharedTransport for A2A calls."""

    def __init__(self, transport: a2a_http.AsyncBaseTransport) -> None:
        self.transport = transport

    async def handle_async_request(self, request: a2a_http.Request) -> a2a_http.Response:
        return await self.transport.handle_async_request(request)

    async def aclose(self) -> None:
        pass


class RedirectRefusedError(httpx2.RequestError):
    """A downstream redirect would change the method, origin or credentials."""


class A2ARedirectRefusedError(a2a_http.RequestError):
    """Classic httpx counterpart of RedirectRefusedError for the A2A SDK."""


type _Request = httpx2.Request | a2a_http.Request
type _ErrorFactory = Callable[..., httpx2.RequestError | a2a_http.RequestError]


def _is_same_origin_redirect(sent: _Request, target: _Request) -> bool:
    """Match the MCP SDK's redirect policy using the requests built by either HTTP library."""
    source, dest = sent.url, target.url
    if sent.method != target.method or source.host != dest.host:
        return False
    if dest.userinfo and dest.userinfo != source.userinfo:
        return False
    if source.scheme == dest.scheme:
        return source.port == dest.port
    # Both libraries normalize the scheme's default port to None.
    return source.scheme == "http" and dest.scheme == "https" and source.port is None and dest.port is None


async def _send_within_origin[R: httpx2.Response | a2a_http.Response](
    send: Callable[..., Awaitable[R]],
    request: _Request,
    options: dict[str, Any],
    *,
    max_redirects: int,
    refused: _ErrorFactory,
    too_many: _ErrorFactory,
) -> R:
    """Drive redirects one hop at a time, leaving the final response to its caller."""
    options["follow_redirects"] = False
    followed = 0
    while True:
        response = await send(request, **options)
        target = response.next_request
        if target is None:
            return response
        try:
            if not _is_same_origin_redirect(response.request, target):
                # Proxies log the exception, so never include the redirect URL.
                raise refused(_MSG_REDIRECT_REFUSED, request=response.request)
            if followed >= max_redirects:
                raise too_many(_MSG_TOO_MANY_REDIRECTS, request=response.request)
            await response.aread()  # Return the connection to the pool before the next hop.
        finally:
            await response.aclose()
        request = target
        followed += 1


class _SameOriginClient(httpx2.AsyncClient):
    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        return await _send_within_origin(
            super().send,
            request,
            kwargs,
            max_redirects=self.max_redirects,
            refused=RedirectRefusedError,
            too_many=httpx2.TooManyRedirects,
        )


class _SameOriginA2AClient(a2a_http.AsyncClient):
    async def send(self, request: a2a_http.Request, **kwargs: Any) -> a2a_http.Response:
        return await _send_within_origin(
            super().send,
            request,
            kwargs,
            max_redirects=self.max_redirects,
            refused=A2ARedirectRefusedError,
            too_many=a2a_http.TooManyRedirects,
        )


def _configure_borrowed_pool(client_kwargs: dict[str, Any]) -> None:
    _reject_proxy_kwarg(client_kwargs)
    if client_kwargs.pop("mounts", None):
        raise ValueError("Custom mounts cannot replace the borrowed transport")
    client_kwargs["trust_env"] = False


def per_call_httpx2_client(
    transport: httpx2.AsyncBaseTransport, *, allow_cross_origin_redirects: bool = False, **client_kwargs: Any
) -> httpx2.AsyncClient:
    """Borrow a pool for one call. Never cache or share the client, which stores cookies."""
    _configure_borrowed_pool(client_kwargs)
    client_kwargs["transport"] = SharedTransport(transport)
    if allow_cross_origin_redirects:
        # Only Skill Sync's fixed GitHub endpoints need cross-host archive redirects.
        client_kwargs["follow_redirects"] = True
        return httpx2.AsyncClient(**client_kwargs)
    return _SameOriginClient(**client_kwargs)


def per_call_a2a_client(transport: a2a_http.AsyncBaseTransport, **client_kwargs: Any) -> a2a_http.AsyncClient:
    """Borrow a pool for one A2A call. Never cache or share the client, which stores cookies."""
    _configure_borrowed_pool(client_kwargs)
    return _SameOriginA2AClient(transport=SharedA2ATransport(transport), **client_kwargs)


def _extract_transport_kwargs(
    *,
    limits: Any | None,
    client_kwargs: dict[str, Any],
) -> dict[str, Any]:
    transport_kwargs: dict[str, Any] = {}
    if limits is not None:
        transport_kwargs["limits"] = limits
    for key in _TRANSPORT_ONLY_KWARGS:
        if key in client_kwargs:
            transport_kwargs[key] = client_kwargs.pop(key)
    return transport_kwargs


def guarded_httpx2_client(
    *,
    limits: httpx2.Limits | None = None,
    **client_kwargs: Any,
) -> httpx2.AsyncClient:
    """Create an ``httpx2.AsyncClient`` backed by a guarded transport with ``trust_env=False``."""
    transport_kwargs = _extract_transport_kwargs(limits=limits, client_kwargs=client_kwargs)
    client_kwargs["transport"] = guarded_httpx2_transport(**transport_kwargs)
    client_kwargs["trust_env"] = False
    return httpx2.AsyncClient(**client_kwargs)


def guarded_a2a_client(
    *,
    limits: a2a_http.Limits | None = None,
    **client_kwargs: Any,
) -> a2a_http.AsyncClient:
    """Create a classic ``a2a_http.AsyncClient`` backed by a guarded transport with ``trust_env=False``."""
    transport_kwargs = _extract_transport_kwargs(limits=limits, client_kwargs=client_kwargs)
    client_kwargs["transport"] = guarded_a2a_transport(**transport_kwargs)
    client_kwargs["trust_env"] = False
    return a2a_http.AsyncClient(**client_kwargs)


def internal_httpx2_client(**client_kwargs: Any) -> httpx2.AsyncClient:
    """Create an unguarded ``httpx2.AsyncClient`` for trusted deployment-configured or control-plane targets.

    Use ONLY when the destination comes from deployment config or a provider control plane
    (never from user-registered URLs, agent cards, or OAuth metadata).
    """
    return httpx2.AsyncClient(**client_kwargs)


def internal_a2a_client(**client_kwargs: Any) -> a2a_http.AsyncClient:
    """Create an unguarded classic ``a2a_http.AsyncClient`` for trusted control-plane targets.

    Use ONLY when the destination comes from deployment config or an admin-only federation
    control plane (never from user-steered destinations).
    """
    return a2a_http.AsyncClient(**client_kwargs)


def guarded_mcp_http_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
) -> httpx2.AsyncClient:
    """``McpHttpClientFactory`` matching ``create_mcp_http_client`` defaults on a guarded transport."""
    from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

    if timeout is None:
        timeout = httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT)
    kwargs: dict[str, Any] = {"timeout": timeout}
    if headers is not None:
        kwargs["headers"] = headers
    if auth is not None:
        kwargs["auth"] = auth
    return guarded_httpx2_client(**kwargs)


async def validate_egress_url(url: str) -> None:
    """Validate a user-supplied URL against the active egress policy before saving or probing.

    Raises ``EgressDeniedError`` with a fixed, IP-free message when rejected.
    """
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise EgressDeniedError(_MSG_NO_HOST) from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise EgressDeniedError(_MSG_BAD_SCHEME)

    if parsed.username is not None or parsed.password is not None:
        raise EgressDeniedError(_MSG_USERINFO)

    host = parsed.hostname
    if not host:
        raise EgressDeniedError(_MSG_NO_HOST)

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
        with anyio.fail_after(VALIDATE_DNS_TIMEOUT_SECONDS):
            infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError, TimeoutError) as exc:
        raise EgressDeniedError(_MSG_UNRESOLVED) from exc

    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise EgressDeniedError(_MSG_UNRESOLVED)

    policy = get_egress_policy()
    for addr in addresses:
        try:
            policy.check_address(addr, host)
        except EgressDeniedError as exc:
            raise EgressDeniedError(_MSG_BLOCKED_ADDRESS) from exc
