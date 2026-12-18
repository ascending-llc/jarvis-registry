from starlette.requests import cookie_parser


def extract_csrf(cookie: str) -> str | None:
    """Read a browser Cookie header, preferring the host-bound token in either order."""
    cookies = cookie_parser(cookie)
    return cookies.get("__Host-jarvis_registry_csrf", cookies.get("jarvis_registry_csrf"))
