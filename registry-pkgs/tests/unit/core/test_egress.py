from __future__ import annotations

import socket
from collections.abc import AsyncIterator, Callable
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import anyio
import httpcore
import httpcore2
import httpx2
import pytest

from registry_pkgs.core import a2a_http, egress
from registry_pkgs.core.egress import (
    EgressDeniedError,
    EgressPolicy,
    GuardedNetworkBackend,
    configure_egress_policy,
    get_egress_policy,
    guarded_a2a_client,
    guarded_a2a_transport,
    guarded_httpx2_client,
    guarded_httpx2_transport,
    guarded_mcp_http_client_factory,
    per_call_a2a_client,
    per_call_httpx2_client,
    validate_egress_url,
)


def _addrinfo_for(*ips: str) -> list[tuple[Any, ...]]:
    result = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 80, 0, 0) if family == socket.AF_INET6 else (ip, 80)
        result.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return result


@pytest.fixture(autouse=True)
def _reset_egress_policy():
    previous = get_egress_policy()
    configure_egress_policy(EgressPolicy())
    try:
        yield
    finally:
        configure_egress_policy(previous)


@pytest.mark.unit
class TestEgressPolicy:
    @pytest.mark.parametrize(
        "address",
        [
            "0.0.0.0",
            "0.1.2.3",
            "127.0.0.1",
            "127.255.255.254",
            "::ffff:127.0.0.1",
            "169.254.169.254",
            "169.254.170.2",
            "::ffff:169.254.169.254",
            "224.0.0.1",
            "240.0.0.1",
            "::",
            "::1",
            "fe80::1",
            "fe80::1%en0",
            "ff02::1",
            "fd00:ec2::254",
            "64:ff9b::7f00:1",
            "64:ff9b::a9fe:a9fe",
            "64:ff9b::e000:1",
        ],
    )
    def test_always_denied_addresses_rejected_even_with_allowlist(self, address: str):
        policy = EgressPolicy.from_settings(
            cidrs=["10.0.0.0/8"],
            hosts=["allowed.internal", "*.internal"],
        )
        with pytest.raises(EgressDeniedError):
            policy.check_address(address, "allowed.internal")

    @pytest.mark.parametrize(
        "address",
        [
            "10.0.0.1",
            "172.16.0.5",
            "192.168.1.10",
            "100.64.0.1",
            "198.18.0.1",
            "fc00::1",
            "fd12:3456::1",
            "2002:c000:0204::1",
            "64:ff9b::a00:1",
            "64:ff9b:1::a00:1",
            "::ffff:10.0.0.1",
        ],
    )
    def test_non_global_and_nat64_denied_by_default(self, address: str):
        policy = EgressPolicy()
        with pytest.raises(EgressDeniedError):
            policy.check_address(address, "internal.example.com")

    @pytest.mark.parametrize(
        ("address", "cidr"),
        [
            ("10.0.0.1", "10.0.0.0/8"),
            ("172.16.5.4", "172.16.0.0/12"),
            ("192.168.1.10", "192.168.0.0/16"),
            ("100.64.0.1", "100.64.0.0/10"),
            ("fd12:3456::1", "fd12:3456::/32"),
            ("64:ff9b::a00:1", "10.0.0.0/8"),
            ("::ffff:10.0.0.1", "10.0.0.0/8"),
        ],
    )
    def test_private_and_nat64_allowed_by_matching_cidr(self, address: str, cidr: str):
        policy = EgressPolicy.from_settings(cidrs=[cidr], hosts=[])
        policy.check_address(address, "internal.example.com")

    def test_private_allowed_by_exact_or_wildcard_host(self):
        policy = EgressPolicy.from_settings(
            cidrs=[],
            hosts=["mcp.internal.example.com", "*.mcp.svc.cluster.local"],
        )
        policy.check_address("10.20.0.5", "MCP.INTERNAL.EXAMPLE.COM.")
        policy.check_address("10.20.0.5", "github.mcp.svc.cluster.local")
        policy.check_address("64:ff9b::a00:1", "github.mcp.svc.cluster.local")

        with pytest.raises(EgressDeniedError):
            policy.check_address("10.20.0.5", "mcp.svc.cluster.local")
        with pytest.raises(EgressDeniedError):
            policy.check_address("10.20.0.5", "other.example.com")

    def test_public_address_allowed_by_default(self):
        policy = EgressPolicy()
        policy.check_address("93.184.216.34", "example.com")
        policy.check_address("2606:2800:220:1:248:1893:25c8:1946", "example.com")
        # NAT64 address of 93.184.216.34: allowed because the embedded IPv4 is public.
        policy.check_address("64:ff9b::5db8:d822", "example.com")

    def test_nat64_private_address_not_allowed_by_ipv6_or_other_ipv4_cidr(self):
        policy = EgressPolicy.from_settings(cidrs=["192.168.0.0/16", "fd12:3456::/32"], hosts=[])
        with pytest.raises(EgressDeniedError):
            policy.check_address("64:ff9b::a00:1", "internal.example.com")

    @pytest.mark.parametrize(
        "bad_cidr",
        [
            "127.0.0.0/8",
            "127.0.0.1/32",
            "169.254.0.0/16",
            "169.254.169.254/32",
            "garbage",
            "",
        ],
    )
    def test_from_settings_rejects_always_denied_or_invalid_cidr(self, bad_cidr: str):
        with pytest.raises(ValueError):
            EgressPolicy.from_settings(cidrs=[bad_cidr], hosts=[])

    @pytest.mark.parametrize(
        "embedded_ipv4_cidr",
        [
            "::ffff:10.0.0.0/104",
            "::ffff:127.0.0.0/104",
            "::ffff:169.254.169.254/128",
            "64:ff9b::/96",
            "64:ff9b::a00:0/104",
            "64:ff9b::/32",
        ],
    )
    def test_from_settings_rejects_ipv6_forms_of_ipv4_cidrs(self, embedded_ipv4_cidr: str):
        with pytest.raises(ValueError, match="list the IPv4 CIDR instead"):
            EgressPolicy.from_settings(cidrs=[embedded_ipv4_cidr], hosts=[])

    def test_from_settings_accepts_nat64_local_use_cidr(self):
        policy = EgressPolicy.from_settings(cidrs=["64:ff9b:1::/48"], hosts=[])
        policy.check_address("64:ff9b:1::a00:1", "internal.example.com")

    @pytest.mark.parametrize(
        "bad_host",
        [
            "https://mcp.internal.example.com",
            "mcp.internal.example.com:8080",
            "mcp.internal.example.com/path",
            "user@mcp.internal.example.com",
            "*",
            "*.",
            "*.*.example.com",
            "foo*.example.com",
        ],
    )
    def test_from_settings_rejects_invalid_hosts(self, bad_host: str):
        with pytest.raises(ValueError):
            EgressPolicy.from_settings(cidrs=[], hosts=[bad_host])

    def test_fail_closed_before_configuration(self):
        with pytest.raises(EgressDeniedError):
            get_egress_policy().check_address("10.0.0.1", "internal.test")


@pytest.mark.unit
class TestValidateEgressUrl:
    @pytest.mark.asyncio
    async def test_rejects_bad_scheme(self):
        with pytest.raises(EgressDeniedError, match=r"^URL is not allowed: the scheme must be http or https$"):
            await validate_egress_url("file:///etc/passwd")

    @pytest.mark.asyncio
    async def test_rejects_empty_host(self):
        with pytest.raises(EgressDeniedError, match=r"^URL is not allowed: it has no host$"):
            await validate_egress_url("https:///path")

    @pytest.mark.asyncio
    async def test_rejects_userinfo(self):
        with pytest.raises(EgressDeniedError, match=r"^URL is not allowed: credentials in the URL are not supported$"):
            await validate_egress_url("https://user:pass@example.com/mcp")

    @pytest.mark.asyncio
    async def test_rejects_unresolved_host(self, monkeypatch: pytest.MonkeyPatch):
        async def fail_getaddrinfo(*args, **kwargs):
            raise socket.gaierror("NXDOMAIN")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fail_getaddrinfo)
        with pytest.raises(EgressDeniedError, match=r"^URL is not allowed: its host could not be resolved$"):
            await validate_egress_url("https://does-not-exist.invalid/mcp")

    @pytest.mark.asyncio
    async def test_rejects_host_whose_lookup_times_out(self, monkeypatch: pytest.MonkeyPatch):
        async def hanging_getaddrinfo(*args, **kwargs):
            await anyio.sleep(10)
            return _addrinfo_for("93.184.216.34")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", hanging_getaddrinfo)
        monkeypatch.setattr(egress, "VALIDATE_DNS_TIMEOUT_SECONDS", 0.01)
        with pytest.raises(EgressDeniedError, match=r"^URL is not allowed: its host could not be resolved$"):
            await validate_egress_url("https://slow-dns.example.test/mcp")

    @pytest.mark.asyncio
    async def test_rejects_nat64_address_of_link_local_range(self, monkeypatch: pytest.MonkeyPatch):
        configure_egress_policy(EgressPolicy.from_settings(cidrs=[], hosts=["nat64.example.test"]))

        async def nat64_getaddrinfo(*args, **kwargs):
            return _addrinfo_for("64:ff9b::a9fe:a9fe")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", nat64_getaddrinfo)
        with pytest.raises(
            EgressDeniedError,
            match=r"^URL is not allowed: its host resolves to a blocked network address$",
        ):
            await validate_egress_url("https://nat64.example.test/mcp")

    @pytest.mark.asyncio
    async def test_rejects_mixed_public_and_private_resolution(self, monkeypatch: pytest.MonkeyPatch):
        async def mixed_getaddrinfo(*args, **kwargs):
            return _addrinfo_for("93.184.216.34", "10.0.0.5")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", mixed_getaddrinfo)
        with pytest.raises(
            EgressDeniedError,
            match=r"^URL is not allowed: its host resolves to a blocked network address$",
        ) as exc_info:
            await validate_egress_url("https://mixed.example.test/mcp")
        assert "10.0.0.5" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_allows_public_url(self, monkeypatch: pytest.MonkeyPatch):
        async def public_getaddrinfo(*args, **kwargs):
            return _addrinfo_for("93.184.216.34")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", public_getaddrinfo)
        await validate_egress_url("https://public.example.test/mcp")


@pytest.mark.unit
class TestGuardedNetworkBackend:
    @pytest.mark.asyncio
    async def test_denied_host_never_reaches_inner_backend(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[tuple[str, int]] = []

        class RecordingBackend:
            async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> Any:
                calls.append((host, port))
                return object()

            async def sleep(self, seconds: float) -> None:
                pass

        async def fake_getaddrinfo(host, port, **kwargs):
            return _addrinfo_for("10.0.0.5")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fake_getaddrinfo)
        backend = GuardedNetworkBackend(RecordingBackend(), connect_error_cls=httpcore2.ConnectError)

        with pytest.raises(httpcore2.ConnectError, match="Destination address is not allowed by the egress policy"):
            await backend.connect_tcp("internal.test", 8080)

        assert calls == []

    @pytest.mark.asyncio
    async def test_allowed_host_connects_by_ip_literal(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[tuple[str, int]] = []

        class RecordingBackend:
            async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> Any:
                calls.append((host, port))
                return "stream"

            async def sleep(self, seconds: float) -> None:
                pass

        async def fake_getaddrinfo(host, port, **kwargs):
            return _addrinfo_for("93.184.216.34")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fake_getaddrinfo)
        backend = GuardedNetworkBackend(RecordingBackend(), connect_error_cls=httpcore2.ConnectError)

        stream = await backend.connect_tcp("public.test", 443)
        assert stream == "stream"
        assert calls == [("93.184.216.34", 443)]

    @pytest.mark.asyncio
    async def test_unix_socket_is_denied(self):
        backend = GuardedNetworkBackend(object(), connect_error_cls=httpcore2.ConnectError)
        with pytest.raises(httpcore2.ConnectError, match="Destination address is not allowed by the egress policy"):
            await backend.connect_unix_socket("/var/run/docker.sock")

    @pytest.mark.asyncio
    async def test_connect_tcp_enforces_shared_timeout_budget_across_ips(self, monkeypatch: pytest.MonkeyPatch):
        seen_attempts: list[tuple[str, float | None]] = []

        class SlowFailingBackend:
            async def connect_tcp(self, host: str, port: int, timeout: float | None = None, **kwargs: Any) -> Any:
                seen_attempts.append((host, timeout))
                await egress.anyio.sleep(0.06)
                raise httpcore2.ConnectTimeout("first IP timed out")

            async def sleep(self, seconds: float) -> None:
                pass

        async def fake_getaddrinfo(host, port, **kwargs):
            return _addrinfo_for("93.184.216.34", "93.184.216.35")

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fake_getaddrinfo)
        backend = GuardedNetworkBackend(
            SlowFailingBackend(),
            connect_error_cls=httpcore2.ConnectError,
            connect_timeout_cls=httpcore2.ConnectTimeout,
        )

        with pytest.raises(httpcore2.ConnectTimeout):
            await backend.connect_tcp("public.test", 443, timeout=0.05)

        # Budget was exhausted by the first IP, so the second IP must not be attempted.
        assert len(seen_attempts) == 1
        assert seen_attempts[0][0] == "93.184.216.34"

    @pytest.mark.asyncio
    async def test_redirect_recheck_end_to_end_httpx2(self, monkeypatch: pytest.MonkeyPatch):
        async def fake_getaddrinfo(host, port, **kwargs):
            if host == "public.test":
                return _addrinfo_for("93.184.216.34")
            return _addrinfo_for(host)

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fake_getaddrinfo)

        mock_inner = httpcore2.AsyncMockBackend(
            [b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest/meta-data/\r\nContent-Length: 0\r\n\r\n"]
        )
        connect_calls: list[str] = []
        orig_connect = mock_inner.connect_tcp

        async def counting_connect(host: str, port: int, **kwargs: Any):
            connect_calls.append(host)
            return await orig_connect(host, port, **kwargs)

        mock_inner.connect_tcp = counting_connect  # type: ignore[method-assign]

        async with guarded_httpx2_client(follow_redirects=True) as client:
            client._transport._pool._network_backend._inner = mock_inner  # type: ignore[attr-defined]
            with pytest.raises(httpx2.ConnectError):
                await client.get("http://public.test/start")

        assert connect_calls == ["93.184.216.34"]

    @pytest.mark.asyncio
    async def test_redirect_recheck_end_to_end_a2a_client(self, monkeypatch: pytest.MonkeyPatch):
        async def fake_getaddrinfo(host, port, **kwargs):
            if host == "public.test":
                return _addrinfo_for("93.184.216.34")
            return _addrinfo_for(host)

        monkeypatch.setattr(egress.anyio, "getaddrinfo", fake_getaddrinfo)

        mock_inner = httpcore.AsyncMockBackend(
            [b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest/meta-data/\r\nContent-Length: 0\r\n\r\n"]
        )
        connect_calls: list[str] = []
        orig_connect = mock_inner.connect_tcp

        async def counting_connect(host: str, port: int, **kwargs: Any):
            connect_calls.append(host)
            return await orig_connect(host, port, **kwargs)

        mock_inner.connect_tcp = counting_connect  # type: ignore[method-assign]

        async with guarded_a2a_client(follow_redirects=True) as client:
            client._transport._pool._network_backend._inner = mock_inner  # type: ignore[attr-defined]
            with pytest.raises(a2a_http.ConnectError):
                await client.get("http://public.test/start")

        assert connect_calls == ["93.184.216.34"]

    def test_private_attribute_pin(self):
        httpx2_transport = guarded_httpx2_transport()
        a2a_transport = guarded_a2a_transport()
        assert isinstance(httpx2_transport._pool._network_backend, GuardedNetworkBackend)
        assert isinstance(a2a_transport._pool._network_backend, GuardedNetworkBackend)

    def test_guarded_mcp_http_client_factory(self):
        client = guarded_mcp_http_client_factory(headers={"X-Test": "1"})
        assert client._trust_env is False
        assert isinstance(client._transport._pool._network_backend, GuardedNetworkBackend)  # type: ignore[attr-defined]

    def test_guarded_factories_reject_proxy(self):
        with pytest.raises(ValueError, match="Outbound proxy is not supported"):
            guarded_httpx2_transport(proxy="http://proxy.internal:8080")
        with pytest.raises(ValueError, match="Outbound proxy is not supported"):
            guarded_a2a_transport(proxy="http://proxy.internal:8080")
        with pytest.raises(ValueError, match="Outbound proxy is not supported"):
            guarded_httpx2_client(proxy="http://proxy.internal:8080")
        with pytest.raises(ValueError, match="Outbound proxy is not supported"):
            guarded_a2a_client(proxy="http://proxy.internal:8080")

    def test_no_unmanaged_async_client_calls_in_production_code(self):
        """Every production AsyncClient(...) must go through egress.py factories or SharedTransport."""
        import ast
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[4]
        allowed_files = {
            "registry-pkgs/src/registry_pkgs/core/egress.py",
            "registry/src/registry/core/mcp_downstream.py",
            "registry/src/registry/core/mcp_transport.py",
        }
        violations: list[str] = []
        for src_dir in ("registry-pkgs/src", "registry/src", "workflow-worker/src"):
            root = repo_root / src_dir
            if not root.exists():
                continue
            for py_file in sorted(root.rglob("*.py")):
                rel = py_file.relative_to(repo_root).as_posix()
                if rel in allowed_files:
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    is_async_client = (isinstance(func, ast.Attribute) and func.attr == "AsyncClient") or (
                        isinstance(func, ast.Name) and func.id == "AsyncClient"
                    )
                    if is_async_client:
                        violations.append(f"{rel}:{node.lineno}")
        assert violations == [], (
            "Direct AsyncClient() calls are disallowed outside egress.py factories; "
            f"use guarded_*_client or internal_*_client instead: {violations}"
        )


type _Request = httpx2.Request | a2a_http.Request
type _Response = httpx2.Response | a2a_http.Response
type _ClientFactory = Callable[..., httpx2.AsyncClient | a2a_http.AsyncClient]


async def _body() -> AsyncIterator[bytes]:
    yield b"payload"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http", "new_client"),
    [(httpx2, per_call_httpx2_client), (a2a_http, per_call_a2a_client)],
    ids=["httpx2", "a2a"],
)
class TestPerCallClients:
    async def test_isolated_cookies_over_one_borrowed_pool(self, http: ModuleType, new_client: _ClientFactory) -> None:
        cookies: list[str | None] = []

        def respond(request: _Request) -> _Response:
            cookies.append(request.headers.get("cookie"))
            return http.Response(200, headers={"Set-Cookie": f"session={len(cookies)}; Path=/"})

        url = "https://service.test/mcp"
        async with http.MockTransport(respond) as pool:
            pool.aclose = AsyncMock()
            async with new_client(pool, trust_env=True) as first:
                assert not first.trust_env
                await first.get(url)
                async with new_client(pool) as second:
                    await second.get(url)
                    await second.get(url)
                await first.get(url)
            async with new_client(pool) as third:
                await third.get(url)
            assert cookies == [None, None, "session=2", "session=1", None]
            pool.aclose.assert_not_awaited()
        pool.aclose.assert_awaited_once()

    async def test_pool_cannot_be_replaced_by_proxy_or_mounts(
        self, http: ModuleType, new_client: _ClientFactory
    ) -> None:
        async with http.MockTransport(lambda _: http.Response(200)) as pool:
            with pytest.raises(ValueError, match="Outbound proxy"):
                new_client(pool, proxy="https://proxy.test")
            with pytest.raises(ValueError, match="mounts"):
                new_client(pool, mounts={"all://": pool})

    @pytest.mark.parametrize("status", [307, 308])
    async def test_post_redirect_keeps_body_and_cookie_and_streams_final_response(
        self, http: ModuleType, new_client: _ClientFactory, status: int
    ) -> None:
        sent: list[_Request] = []
        redirect = http.Response(
            status, headers={"Location": "/mcp/", "Set-Cookie": "sid=one; Path=/"}, content=_body()
        )

        def respond(request: _Request) -> _Response:
            sent.append(request)
            if len(sent) == 1:
                return redirect
            assert redirect.is_closed and redirect.content == b"payload"
            return http.Response(200, content=_body())

        async with new_client(http.MockTransport(respond), max_redirects=1) as client:
            async with client.stream("POST", "https://service.test/mcp", content=b"message") as response:
                assert not response.is_closed
                assert await response.aread() == b"payload"
        assert [(r.method, r.url.path, r.content, r.headers.get("cookie")) for r in sent] == [
            ("POST", "/mcp", b"message", None),
            ("POST", "/mcp/", b"message", "sid=one"),
        ]

    async def test_failed_redirect_read_closes_response_without_following(
        self, http: ModuleType, new_client: _ClientFactory
    ) -> None:
        async def broken_body() -> AsyncIterator[bytes]:
            yield b"partial"
            raise OSError("stream failed")

        redirect = http.Response(307, headers={"Location": "/next"}, content=broken_body())
        respond = AsyncMock(return_value=redirect)
        async with new_client(http.MockTransport(respond)) as client:
            with pytest.raises(OSError, match="stream failed"):
                await client.send(http.Request("GET", "https://service.test/"), stream=True)
        respond.assert_awaited_once()
        assert redirect.is_closed

    @pytest.mark.parametrize(
        ("source", "location"),
        [
            ("https://service.test/old", "https://service.test/new"),
            ("http://service.test:80/old", "https://service.test:443/new"),
            ("https://service.test:8000/old", "https://service.test:8000/new"),
        ],
    )
    async def test_get_follows_same_origin_and_default_port_upgrade(
        self, http: ModuleType, new_client: _ClientFactory, source: str, location: str
    ) -> None:
        def respond(request: _Request) -> _Response:
            if request.url.path == "/old":
                return http.Response(301, headers={"Location": location})
            return http.Response(200)

        async with new_client(http.MockTransport(respond)) as client:
            response = await client.get(source)
        assert response.status_code == 200
        assert response.request.method == "GET"
        assert response.request.url == http.URL(location)

    @pytest.mark.parametrize(
        ("source", "status", "location"),
        [
            ("https://service.test", 301, "/new"),
            ("https://service.test", 302, "/new"),
            ("https://service.test", 303, "/new"),
            ("https://service.test", 307, "https://other.test"),
            ("https://service.test", 307, "https://service.test:8443"),
            ("https://service.test", 307, "http://service.test"),
            ("http://service.test:8080", 307, "https://service.test"),
            ("https://service.test", 307, "https://userinfo@service.test"),
        ],
    )
    async def test_refuses_before_sending_next_request_and_closes_response(
        self, http: ModuleType, new_client: _ClientFactory, source: str, status: int, location: str
    ) -> None:
        redirect = http.Response(status, headers={"Location": location + "/private?query=value"}, content=_body())
        sent: list[_Request] = []

        def respond(request: _Request) -> _Response:
            sent.append(request)
            return redirect if len(sent) == 1 else http.Response(200)

        async with new_client(http.MockTransport(respond), follow_redirects=True) as client:
            request = http.Request("POST", source, content=b"message")
            with pytest.raises(http.RequestError) as exc:
                await client.send(request, stream=True, follow_redirects=True)
        assert sent == [request]
        assert exc.value.request is request
        assert str(exc.value) == "Downstream redirect refused"
        assert redirect.is_closed

    @pytest.mark.parametrize("max_redirects", [0, 2])
    async def test_loop_stops_at_budget_and_releases_every_response(
        self, http: ModuleType, new_client: _ClientFactory, max_redirects: int
    ) -> None:
        responses: list[_Response] = []

        def respond(request: _Request) -> _Response:
            assert len(responses) <= max_redirects
            response = http.Response(307, headers={"Location": "/loop"}, content=_body())
            responses.append(response)
            return response

        async with new_client(http.MockTransport(respond), max_redirects=max_redirects) as client:
            with pytest.raises(http.TooManyRedirects):
                await client.send(http.Request("GET", "https://service.test/loop"), stream=True)
        assert len(responses) == max_redirects + 1
        assert all(response.is_closed for response in responses)
