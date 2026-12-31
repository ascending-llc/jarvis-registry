"""Shared ``redirect_uri`` validation for OAuth flows (DCR registration + authorization).

Both ``auth-server`` (first-party ``/oauth2/*`` flow) and ``registry`` (per-server downstream
direct-connect flow) accept client-supplied ``redirect_uri`` values that later become 302 redirect
sinks. The same anti-open-redirect / anti-SSRF rules must apply in both places, so the single source
of truth lives here in ``registry-pkgs`` where both workspaces can import it.

Both phases reject non-ASCII hosts and non-canonical IPv4 addresses in HTTP(S) URIs because
browsers may interpret them as different addresses. Each phase also applies its own rules:

* **Registration** (``validate_registration_redirect_uri``): structural allow/deny applied once when a
  client registers a ``redirect_uri``. Rejects dangerous schemes (``javascript:``, ``data:`` …),
  non-loopback ``http://``, ``https://`` to private/loopback/link-local/unspecified IPs, and any URI
  carrying a fragment. Native-app private-use schemes (RFC 8252 §7.1, e.g. ``vscode://``) are allowed.
* **Authorization** (``redirect_uri_matches``): compares a request-time ``redirect_uri`` against a
  previously registered one. Exact match for normal URIs; loopback URIs match on scheme+host+path and
  ignore the port (RFC 8252 §7.3 — native apps bind an ephemeral loopback port per launch).
"""

import ipaddress
import re
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})

VENDOR_BROKER_REDIRECT_URIS = frozenset(
    {
        "https://vscode.dev/redirect",
    }
)

BLOCKED_REDIRECT_SCHEMES = frozenset(
    {
        # Browser-executing schemes.
        "javascript",
        "data",
        "vbscript",
        "file",
        "blob",
        "about",
        # Network / remote-transport schemes — would exfiltrate the code off the local device.
        "ftp",
        "ftps",
        "gopher",
        "ws",
        "wss",
        "mailto",
        "sms",
        "tel",
    }
)

# WHATWG URL parsers attempt IPv4 parsing when the last host label matches.
_IPV4_NUMBER_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")


def _is_noncanonical_ipv4(host: str) -> bool:
    """Return whether a lowercase hostname triggers IPv4 parsing but lacks canonical form."""
    if ":" in host:  # IPv6 literal
        return False

    last_label = host.removesuffix(".").rpartition(".")[2]
    if not _IPV4_NUMBER_LABEL.fullmatch(last_label):
        return False

    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return True
    return False


def _parse_unambiguous_redirect_uri(redirect_uri: str) -> SplitResult:
    """Parse a redirect URI after rejecting syntax browsers may interpret differently."""
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in redirect_uri):
        raise ValueError("redirect_uri must not contain whitespace or control characters")
    if "\\" in redirect_uri:
        raise ValueError("redirect_uri must not contain backslashes")

    parts = urlsplit(redirect_uri)
    if parts.username is not None or parts.password is not None:
        raise ValueError("redirect_uri must not contain user information")

    # Accessing ``port`` validates that it is numeric and in the valid TCP range.
    port = parts.port
    if port == 0:
        raise ValueError("redirect_uri port must be between 1 and 65535")
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return parts

    hostname = parts.hostname
    if hostname is None:
        return parts
    if "%" in parts.netloc:
        raise ValueError("http(s) redirect_uri host must not use percent encoding")
    # Lowercasing in parts.hostname can hide non-ASCII characters such as the Kelvin sign.
    if not parts.netloc.isascii():
        raise ValueError("http(s) redirect_uri host must be ASCII")
    if _is_noncanonical_ipv4(hostname):
        raise ValueError("http(s) redirect_uri has an invalid or non-canonical IPv4 host")

    canonical_host = f"[{hostname}]" if ":" in hostname else hostname
    canonical_authority = f"{canonical_host}:{port}" if port is not None else canonical_host
    if parts.netloc.lower() != canonical_authority.lower():
        raise ValueError("http(s) redirect_uri authority is ambiguous")
    return parts


def is_loopback_host(host: str | None) -> bool:
    """Return True for ``localhost`` / ``127.0.0.1`` / ``[::1]`` (host as returned by ``.hostname``)."""
    if not host:
        return False
    return host.lower() in LOOPBACK_HOSTNAMES


def is_safe_unverified_redirect_target(
    redirect_uri: str,
    trusted_exact_uris: frozenset[str] = frozenset(),
) -> bool:
    """Return whether an OAuth error may be relayed to an otherwise unverified redirect target.

    Only exact trusted URIs and plaintext HTTP loopback listeners are accepted. Parsing failures and
    fragments fail closed. Callers must still require an explicit user action before redirecting.
    """
    try:
        parts = _parse_unambiguous_redirect_uri(redirect_uri)
        hostname = parts.hostname
    except ValueError:
        return False

    if parts.fragment:
        return False

    if redirect_uri in trusted_exact_uris:
        return True

    return parts.scheme.lower() == "http" and is_loopback_host(hostname)


def build_oauth_error_redirect_url(
    redirect_uri: str,
    error: str,
    error_description: str,
    state: str | None = None,
) -> str:
    """Append an RFC 6749-shaped error to an already trusted redirect URI.

    Existing query parameters are preserved, while OAuth error fields are replaced so stale values
    cannot conflict with the current result. The caller is responsible for trusting ``redirect_uri``.
    """
    parts = _parse_unambiguous_redirect_uri(redirect_uri)
    reserved_params = {"error", "error_description", "state"}
    query_params = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in reserved_params
    ]
    query_params.extend(
        [
            ("error", error),
            ("error_description", error_description),
        ]
    )
    if state is not None:
        query_params.append(("state", state))

    return urlunsplit(parts._replace(query=urlencode(query_params)))


def _is_blocked_https_ip(host: str) -> bool:
    """True if ``host`` is a literal IP in a range that must never be an https redirect target.

    Blocks RFC-1918 private ranges, 169.254.0.0/16 link-local, 127.0.0.0/8 loopback, and 0.0.0.0.
    ``_parse_unambiguous_redirect_uri`` already rejected non-canonical IPv4, so a parse failure
    here is treated as a DNS name, which cannot be range-checked at registration time.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified


def _validate_web_redirect_host(scheme: str, hostname: str | None) -> None:
    """Vet the host of an ``http`` / ``https`` redirect_uri. Raise ``ValueError`` if disallowed.

    PASS: ``https`` to any public host; ``http`` to a loopback host.
    FAIL: missing host; plaintext ``http`` to a non-loopback host; ``https`` to an internal IP.
    """
    host = (hostname or "").lower()

    # No host at all (e.g. "https:///cb"): not a usable callback target.
    if not host:
        raise ValueError("http(s) redirect_uri must include a host")

    if scheme == "http" and not is_loopback_host(host):
        raise ValueError("http redirect_uri is only allowed for loopback hosts (localhost / 127.0.0.1 / [::1])")

    if scheme == "https" and _is_blocked_https_ip(host):
        raise ValueError("https redirect_uri must not target a private, loopback, or link-local address")


def validate_registration_redirect_uri(redirect_uri: str) -> None:
    """Validate a client-supplied ``redirect_uri`` at DCR registration time.

    Returns ``None`` when the URI is acceptable; raises ``ValueError`` (with a human-readable reason)
    otherwise. The URI later becomes a 302 redirect sink that carries the authorization code, so this
    is the anti-open-redirect / anti-SSRF / anti-phishing gate.

    A redirect_uri is ACCEPTED only if it is one of the three forms a real client legitimately uses
    (RFC 6749 §3.1.2 for web apps, RFC 8252 §7 for native apps):

      1. ``https://<public-host>/...``     web / claimed-https callback
      2. ``http://<loopback>/...``         native app loopback listener (localhost / 127.0.0.1 / [::1])
      3. ``<private-use-scheme>:/...``     native app custom scheme, e.g. ``vscode://`` (Cline / VS Code)

    Rules are applied in this order — first match wins:

      | check                                              | result                          |
      |----------------------------------------------------|---------------------------------|
      | no scheme (not an absolute URI)                    | FAIL (RFC 6749 §3.1.2)          |
      | contains a ``#fragment``                           | FAIL (RFC 6749 §3.1.2)          |
      | blocked scheme: javascript/data/ftp/ws/mailto/...  | FAIL (executes in browser, or  |
      |                                                    | leaks code to a remote endpoint)|
      | any other non-http(s) scheme                       | PASS — native private-use scheme|
      | http(s): host vetted by ``_validate_web_redirect_host`` | PASS or FAIL               |
    """
    parts = _parse_unambiguous_redirect_uri(redirect_uri)
    scheme = parts.scheme.lower()

    if not scheme:
        raise ValueError("redirect_uri must be an absolute URI (no scheme found)")
    if parts.fragment:
        raise ValueError("redirect_uri must not contain a fragment (#...)")
    if scheme in BLOCKED_REDIRECT_SCHEMES:
        raise ValueError(f"redirect_uri scheme '{scheme}:' is not allowed")

    # --- Native-app private-use scheme (RFC 8252 §7.1), e.g. vscode:// ---
    # Hands off to a local app, never to a network host, so the host rules below do not apply.
    # Cross-client abuse is prevented by the exact registered==received match at authorization time.
    if scheme not in {"http", "https"}:
        return

    # --- http / https: must point at a vetted host ---
    _validate_web_redirect_host(scheme, parts.hostname)


def redirect_uri_matches(received: str, registered: str) -> bool:
    """Return True if a request-time ``received`` redirect_uri matches a ``registered`` one.

    Non-loopback: exact string match (port included). Loopback: match every component except the
    port so a native app's ephemeral loopback port does not break the match (RFC 8252 §7.3).
    """
    try:
        registered_parts = _parse_unambiguous_redirect_uri(registered)
        received_parts = _parse_unambiguous_redirect_uri(received)
    except ValueError:
        return False

    if not is_loopback_host(registered_parts.hostname):
        return received == registered

    return (
        is_loopback_host(received_parts.hostname)
        and received_parts.scheme.lower() == registered_parts.scheme.lower()
        and (received_parts.hostname or "").lower() == (registered_parts.hostname or "").lower()
        and received_parts.path == registered_parts.path
        and received_parts.query == registered_parts.query
        and received_parts.fragment == registered_parts.fragment
    )
