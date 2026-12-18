"""Registry login and session cookie names."""

from registry_pkgs.core.cookies import host_cookie_name

from .config import settings

# FastAPI binds Cookie aliases at import time. Writers and readers must use the same names.
SESSION_COOKIE_NAME = host_cookie_name("jarvis_registry_session", settings.session_cookie_secure)
REFRESH_COOKIE_NAME = host_cookie_name("jarvis_registry_refresh", settings.session_cookie_secure)
CSRF_COOKIE_NAME = host_cookie_name("jarvis_registry_csrf", settings.session_cookie_secure)
OAUTH2_CODE_VERIFIER_COOKIE_NAME = host_cookie_name("registry_oauth2_code_verifier", settings.session_cookie_secure)
OAUTH2_STATE_NONCE_COOKIE_NAME = host_cookie_name("registry_oauth2_state_nonce", settings.session_cookie_secure)
