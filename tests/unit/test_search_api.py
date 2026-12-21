"""Unit tests for GET /v1/search?q=&filters= endpoint."""

from fastapi.testclient import TestClient

from docksmith.api.deps import get_embedder, get_search_repo
from docksmith.api.main import create_app
from docksmith.config import Settings
from docksmith.ingest.embed import EmbeddingError, FakeEmbedder


class FakeSearchRepo:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def search(self, query_vector, *, k=10, filters=None, strategy="structure", ef_search=40):
        self.calls.append(
            {
                "dims": len(query_vector),
                "k": k,
                "filters": filters,
                "strategy": strategy,
                "ef_search": ef_search,
            }
        )
        return [
            {
                "chunk_id": 101,
                "document_id": "f-abc123",
                "title": "Use multi-stage builds",
                "source_url": "https://docs.docker.com/build/building/multi-stage/",
                "page_no": 1,
                "page_end": 1,
                "headings": ["Use multi-stage builds"],
                "section": "Use multi-stage builds",
                "product": ["build"],
                "topic": ["docker"],
                "topics": ["multi-stage"],
                "doc_kind": "tutorial",
                "text": "Multi-stage builds keep final images small.",
                "score": 0.9123,
                "parent_id": None,
            }
        ]


def _make_client(fake_search=None, fake_embedder=None, vector_dims=384):
    settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/testdb",
        vector_dims=vector_dims,
        _env_file=None,
    )
    app = create_app(settings)
    repo = fake_search or FakeSearchRepo()
    embedder = fake_embedder or FakeEmbedder(dims=vector_dims)
    app.dependency_overrides[get_search_repo] = lambda: repo
    app.dependency_overrides[get_embedder] = lambda: embedder
    return TestClient(app), repo


def test_search_returns_ranked_items_and_parses_filters():
    client, repo = _make_client()
    with client:
        resp = client.get(
            "/v1/search",
            params={
                "q": "multi-stage build",
                "filters": "product:build,topic:docker,doc_section:Overview",
                "k": 5,
                "ef_search": 80,
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["q"] == "multi-stage build"
    assert body["filters"] == {
        "product": "build",
        "topic": "docker",
        "doc_section": "Overview",
    }
    assert body["k"] == 5
    assert body["ef_search"] == 80
    assert body["count"] == 1
    assert body["items"][0]["chunk_id"] == 101
    assert repo.calls[0]["ef_search"] == 80


def test_search_supports_direct_query_params_and_json_filters():
    client, repo = _make_client()
    with client:
        r1 = client.get(
            "/v1/search",
            params={
                "q": "compose volumes",
                "product": "compose",
                "topic": "storage",
                "doc_section": "Volumes",
            },
        )
        r2 = client.get(
            "/v1/search",
            params={"q": "compose", "filters": '{"product":"compose"}'},
        )
    assert r1.status_code == 200
    assert r1.json()["filters"] == {
        "product": "compose",
        "topic": "storage",
        "doc_section": "Volumes",
    }
    assert r2.status_code == 200
    assert r2.json()["filters"] == {"product": "compose"}


def test_search_validates_filters_query_and_embedder_errors():
    client, _ = _make_client()
    with client:
        bad_filter = client.get("/v1/search", params={"q": "build", "filters": "bad-key:val"})
        assert bad_filter.status_code == 400

        empty_q = client.get("/v1/search", params={"q": ""})
        assert empty_q.status_code == 422

    # Dimension mismatch
    mismatch_client, _ = _make_client(fake_embedder=FakeEmbedder(dims=64), vector_dims=384)
    with mismatch_client:
        r_dim = mismatch_client.get("/v1/search", params={"q": "build"})
        assert r_dim.status_code == 500

    # Embedding provider error -> 502
    class BrokenEmbedder:
        model = "broken"
        dims = 384

        async def embed(self, texts, *, query=False):
            raise EmbeddingError("HTTP 503: unavailable", status=503)

    broken_client, _ = _make_client(fake_embedder=BrokenEmbedder())
    with broken_client:
        r_err = broken_client.get("/v1/search", params={"q": "build"})
        assert r_err.status_code == 502

    # Missing API key when calling real get_embedder -> 503
    no_key_settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/testdb",
        gemini_api_key="",
        embed_api_key="",
        _env_file=None,
    )
    app_nokey = create_app(no_key_settings)
    repo = FakeSearchRepo()
    app_nokey.dependency_overrides[get_search_repo] = lambda: repo
    with TestClient(app_nokey) as c_nokey:
        r_503 = c_nokey.get("/v1/search", params={"q": "build"})
        assert r_503.status_code == 503
