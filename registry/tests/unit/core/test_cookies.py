import pytest

from registry.core import cookies
from registry.core.config import settings


@pytest.mark.unit
@pytest.mark.core
def test_registry_cookie_names() -> None:
    prefix = "__Host-" if settings.session_cookie_secure else ""
    assert f"{prefix}jarvis_registry_session" == cookies.SESSION_COOKIE_NAME
    assert f"{prefix}jarvis_registry_refresh" == cookies.REFRESH_COOKIE_NAME
    assert f"{prefix}jarvis_registry_csrf" == cookies.CSRF_COOKIE_NAME
    assert f"{prefix}registry_oauth2_code_verifier" == cookies.OAUTH2_CODE_VERIFIER_COOKIE_NAME
    assert f"{prefix}registry_oauth2_state_nonce" == cookies.OAUTH2_STATE_NONCE_COOKIE_NAME
