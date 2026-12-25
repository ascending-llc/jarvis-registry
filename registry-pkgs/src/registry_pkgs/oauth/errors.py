class AuthenticationError(Exception):
    """Base exception for authentication errors."""

    pass


class OAuthReAuthRequiredError(AuthenticationError):
    """
    OAuth re-authentication is required.

    Raised when:
    - Access token expired and refresh token is invalid/expired
    - User needs to go through OAuth flow again

    Attributes:
        auth_url: The OAuth authorization URL for re-authentication (None for
            non-interactive callers, where no flow is initiated)
        server_name: Name of the server requiring re-auth
    """

    def __init__(self, message: str, auth_url: str | None = None, server_name: str | None = None):
        super().__init__(message)
        self.auth_url = auth_url
        self.server_name = server_name


class OAuthTokenError(AuthenticationError):
    """
    OAuth token operation failed.

    Raised when:
    - Token refresh failed
    - Token validation failed
    - Token service error

    Attributes:
        server_name: Name of the server with token error
        original_error: Original exception if available
    """

    def __init__(self, message: str, server_name: str | None = None, original_error: Exception | None = None):
        super().__init__(message)
        self.server_name = server_name
        self.original_error = original_error


class MissingUserIdError(AuthenticationError):
    """
    User ID is required but not provided.

    Raised when:
    - OAuth server requires user_id for token retrieval
    - User context is missing

    Attributes:
        server_name: Name of the server requiring user_id
    """

    def __init__(self, message: str, server_name: str | None = None):
        super().__init__(message)
        self.server_name = server_name


class ApiKeyError(AuthenticationError):
    """
    API key authentication error.

    Raised when:
    - API key is invalid or malformed
    - API key configuration is incorrect

    Attributes:
        server_name: Name of the server with API key error
    """

    def __init__(self, message: str, server_name: str | None = None):
        super().__init__(message)
        self.server_name = server_name


class OAuthDiscoveryError(AuthenticationError):
    """
    MCP OAuth discovery (RFC 9728 protected-resource metadata, RFC 8414 authorization-server
    metadata) failed: a transport error, an unparseable document, a resource or issuer that
    fails validation, or no authorization-server metadata at any candidate URL.
    """


class OAuthTokenEndpointError(AuthenticationError):
    """
    The token endpoint rejected a refresh or code exchange with a 4xx or a 2xx
    carrying an OAuth error without an access token.

    Attributes:
        error_code: An RFC 6749 §5.2 error (e.g. ``invalid_grant``) or a provider-specific code
            (e.g. ``bad_refresh_token``), or None if absent or unsafe to log.
        status_code: The HTTP status the token endpoint answered with, when known.
    """

    def __init__(self, message: str, error_code: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


class OAuthStaticEndpointsMissingError(AuthenticationError):
    """
    A static-client server's ``config.oauth`` lacks ``authorization_url`` or ``token_url``.

    A static client's secret must only go to endpoints an owner set by hand, never to ones
    discovered from the remote server. This is a configuration error: a new login would fail
    the same way, so callers must not treat it as a re-authorization signal.

    Attributes:
        server_name: Name of the misconfigured server
        missing_fields: The ``config.oauth`` keys that are missing or empty
    """

    def __init__(self, server_name: str, missing_fields: list[str]):
        super().__init__(
            f"OAuth server '{server_name}' uses a static client_id but config.oauth is missing "
            f"{' and '.join(missing_fields)}; an owner must set both authorization_url and token_url"
        )
        self.server_name = server_name
        self.missing_fields = missing_fields


class OAuthRegistrationUnsupportedError(AuthenticationError):
    """The server has no static client_id and its authorization server offers no dynamic client registration."""


class RegistryOAuthStateConflictError(AuthenticationError):
    """Concurrent writers kept winning the compare-and-swap on ``registryOAuth``."""


class OAuthCoordinationError(OAuthTokenError):
    """Temporary coordination failure; must never trigger an interactive login."""


class OAuthFlowStorageError(RuntimeError):
    """Flow persistence failed; distinct from a missing flow or invalid user input."""
