import logging
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

from registry_pkgs.vector.backends.weaviate_store import WeaviateStore


def _make_store(*, enabled: bool) -> WeaviateStore:
    store = WeaviateStore(
        embedding=MagicMock(),
        config={"host": "localhost", "port": 8080},
        embedding_config={"region": "us-east-1"},
        rerank_config={
            "enabled": enabled,
            "model_id": "cohere.rerank-v3-5:0",
            "region": "us-east-1",
            "access_key_id": "AKIA",
            "secret_access_key": "secret",
            "session_token": None,
        },
    )
    # Avoid touching a real Weaviate client / filter normalization.
    store.search = MagicMock(return_value=[MagicMock()])
    store.normalize_filters = MagicMock(side_effect=lambda f: f)
    # Pre-seed the cached Bedrock client so rerank_service.get_bedrock_client() returns it
    # without constructing a real boto3 client.
    store.rerank_service._bedrock_client = MagicMock(name="bedrock_client")
    return store


def test_search_with_rerank_disabled_skips_reranker():
    """When rerank is disabled, fall straight through to plain search."""
    store = _make_store(enabled=False)

    with patch("registry_pkgs.vector.core.reranker.create_reranker") as mock_create:
        store.search_with_rerank(query="q", k=5)

    mock_create.assert_not_called()
    store.search.assert_called_once()
    assert store.search.call_args.kwargs["k"] == 5


def test_search_with_rerank_injects_bedrock_config():
    """Enabled path injects region/model_id/creds/top_n from store config into the reranker."""
    store = _make_store(enabled=True)
    store.search = MagicMock(return_value=[MagicMock() for _ in range(3)])
    reranker = MagicMock()
    reranker.compress_documents.return_value = ["doc"]

    with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=reranker) as mock_create:
        result = store.search_with_rerank(query="q", k=3)

    assert result == ["doc"]
    mock_create.assert_called_once_with(
        reranker_type="bedrock_cohere",
        client=store.rerank_service._bedrock_client,
        region="us-east-1",
        model_id="cohere.rerank-v3-5:0",
        access_key_id="AKIA",
        secret_access_key="secret",
        session_token=None,
        top_n=3,
    )


def test_search_with_rerank_caps_top_n_to_candidate_count(caplog):
    """When fewer candidates than k are found, top_n is capped at len(candidates) so Bedrock accepts it."""
    store = _make_store(enabled=True)
    candidates = [MagicMock(name=f"cand{i}") for i in range(4)]
    store.search = MagicMock(return_value=candidates)

    reranked = [MagicMock(name=f"ranked{i}") for i in range(4)]
    reranker = MagicMock()
    reranker.compress_documents.return_value = reranked

    with caplog.at_level(logging.WARNING, logger="registry_pkgs.vector.core.reranker"):
        with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=reranker) as mock_create:
            result = store.search_with_rerank(query="q", k=5)

    assert result == reranked
    assert mock_create.call_args.kwargs["top_n"] == 4
    reranker.compress_documents.assert_called_once_with(documents=candidates, query="q")
    assert caplog.records == []


def test_search_with_rerank_caps_reranker_kwargs_top_n():
    """Explicit reranker_kwargs['top_n'] is also capped at len(candidates)."""
    store = _make_store(enabled=True)
    candidates = [MagicMock(name=f"cand{i}") for i in range(2)]
    store.search = MagicMock(return_value=candidates)

    reranker = MagicMock()
    reranker.compress_documents.return_value = candidates

    with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=reranker) as mock_create:
        result = store.search_with_rerank(query="q", k=5, reranker_kwargs={"top_n": 10})

    assert result == candidates
    assert mock_create.call_args.kwargs["top_n"] == 2


def test_search_with_rerank_returns_reranked_candidates():
    """Happy path: candidates are fetched once then reranked, returning top k."""
    store = _make_store(enabled=True)
    candidates = [MagicMock(name=f"cand{i}") for i in range(9)]
    store.search = MagicMock(return_value=candidates)

    reranker = MagicMock()
    reranker.compress_documents.return_value = candidates[:3]

    with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=reranker):
        result = store.search_with_rerank(query="q", k=3)

    assert result == candidates[:3]
    store.search.assert_called_once()
    assert store.search.call_args.kwargs["k"] == 9
    reranker.compress_documents.assert_called_once_with(documents=candidates, query="q")


def test_search_with_rerank_falls_back_to_candidates_on_failure():
    """When reranking raises, return candidates[:k] without a second search."""
    store = _make_store(enabled=True)
    candidates = [MagicMock(name=f"cand{i}") for i in range(9)]
    store.search = MagicMock(return_value=candidates)

    reranker = MagicMock()
    reranker.compress_documents.side_effect = RuntimeError("bedrock rerank exploded")

    with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=reranker):
        result = store.search_with_rerank(query="q", k=3)

    assert result == candidates[:3]
    store.search.assert_called_once()


def test_search_with_rerank_returns_empty_when_no_candidates():
    """No candidates means an empty result without invoking the reranker."""
    store = _make_store(enabled=True)
    store.search = MagicMock(return_value=[])

    with patch("registry_pkgs.vector.core.reranker.create_reranker") as mock_create:
        result = store.search_with_rerank(query="q", k=3)

    assert result == []
    mock_create.assert_not_called()


def test_get_bedrock_client_is_cached():
    """The Bedrock client is built once and reused across calls (singleton store)."""
    store = _make_store(enabled=True)
    store.rerank_service._bedrock_client = None  # reset the pre-seeded sentinel

    fake_client = MagicMock(name="bedrock_client")
    with patch("registry_pkgs.vector.core.reranker.create_aws_client", return_value=fake_client) as mock_create:
        first = store.rerank_service.get_bedrock_client()
        second = store.rerank_service.get_bedrock_client()

    assert first is fake_client
    assert second is fake_client
    mock_create.assert_called_once_with(
        service_name="bedrock-agent-runtime",
        region_name="us-east-1",
        aws_access_key_id=SecretStr("AKIA"),
        aws_secret_access_key=SecretStr("secret"),
    )


def test_get_bedrock_client_omits_creds_when_absent():
    """Without static creds, no credential kwargs are passed (default chain / IRSA)."""
    store = _make_store(enabled=True)
    # Reassigning rerank_config must automatically invalidate the cached Bedrock client.
    assert store.rerank_service._bedrock_client is not None
    store.rerank_config = {"enabled": True, "region": "us-west-2"}
    assert store.rerank_service._bedrock_client is None

    fake_client = MagicMock(name="bedrock_client")
    with patch("registry_pkgs.vector.core.reranker.create_aws_client", return_value=fake_client) as mock_create:
        store.rerank_service.get_bedrock_client()

    mock_create.assert_called_once_with(
        service_name="bedrock-agent-runtime",
        region_name="us-west-2",
    )


def test_rerank_config_defaults_apply_when_region_omitted_or_none():
    """Empty or None-valued rerank_config falls back to RerankConfig defaults (region/model_id)."""
    store = _make_store(enabled=True)
    store.rerank_config = {"enabled": True, "region": None, "model_id": None}
    kwargs = store.rerank_service.build_bedrock_rerank_kwargs(top_n=5)
    assert kwargs["region"] == "us-east-1"
    assert kwargs["model_id"] == "cohere.rerank-v3-5:0"
    assert kwargs["top_n"] == 5
