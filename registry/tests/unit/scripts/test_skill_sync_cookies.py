import pytest

from scripts._skill_sync_cookies import extract_csrf


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cookie", "expected"),
    [
        ("version=1; jarvis_registry_csrf=local", "local"),
        ("version=1; __Host-jarvis_registry_csrf=secure", "secure"),
        ("jarvis_registry_csrf=local; __Host-jarvis_registry_csrf=secure", "secure"),
        ("__Host-jarvis_registry_csrf=secure; jarvis_registry_csrf=local", "secure"),
        ("__Host-jarvis_registry_csrf=; jarvis_registry_csrf=local", ""),
        ("other_jarvis_registry_csrf=unrelated", None),
    ],
)
def test_extract_csrf(cookie: str, expected: str | None) -> None:
    assert extract_csrf(cookie) == expected
