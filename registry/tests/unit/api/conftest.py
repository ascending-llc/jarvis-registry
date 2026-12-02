from unittest.mock import Mock

import pytest

from registry_pkgs.core.consent_store import PendingConsentStore


@pytest.fixture
def pending_consent_store() -> Mock:
    store = Mock(spec=PendingConsentStore)
    records: dict[str, dict] = {}
    store.pending = records

    def save(nonce: str, data: dict, ttl_seconds: int = 600) -> None:
        records[nonce] = dict(data)

    store.save.side_effect = save
    store.peek.side_effect = records.get
    store.consume.side_effect = lambda nonce: records.pop(nonce, None)
    return store
