"""Unit tests for embeddings: normalization, batching, retries, pacing, and FakeEmbedder."""

import math

import httpx
import pytest

from docksmith.config import Settings
from docksmith.ingest.embed import (
    ApiEmbedder,
    EmbeddingError,
    FakeEmbedder,
    TokenPace,
    build_embedder,
    cosine,
    fit,
)


async def no_sleep(seconds: float) -> None:
    pass


def test_fit_truncates_and_normalizes_to_unit_length():
    vec = fit([3.0, 4.0, 99.0], 2)
    assert len(vec) == 2
    assert math.isclose(cosine(vec, vec), 1.0, rel_tol=1e-6)
    assert math.isclose(vec[0], 0.6, rel_tol=1e-6)
    assert math.isclose(vec[1], 0.8, rel_tol=1e-6)

    with pytest.raises(EmbeddingError, match="EMBED_DIMS"):
        fit([1.0, 2.0], 4)


async def test_api_embedder_batches_sorts_by_index_and_normalizes():
    seen_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        seen_bodies.append(body)
        # Return out of order to verify index sorting.
        items = [
            {"index": i, "embedding": [float(i + 1), 1.0, 0.0, 0.0]}
            for i in reversed(range(len(body["input"])))
        ]
        return httpx.Response(200, json={"data": items})

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler)
    ) as client:
        embedder = ApiEmbedder(
            "https://fake.test",
            "k",
            "gemini-embedding-001",
            dims=2,
            batch=2,
            client=client,
            sleep=no_sleep,
        )
        vecs = await embedder.embed(["one", "two", "three"])

    assert embedder.requests == 2
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["dimensions"] == 2
    assert len(vecs) == 3
    for vec in vecs:
        assert math.isclose(cosine(vec, vec), 1.0, rel_tol=1e-6)


async def test_api_embedder_applies_query_and_doc_templates_for_gemini2():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.append(json.loads(request.content)["input"][0])
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler)
    ) as client:
        embedder = ApiEmbedder(
            "https://fake.test",
            "k",
            "gemini-embedding-2",
            dims=2,
            client=client,
            sleep=no_sleep,
        )
        await embedder.embed(["doc text"], query=False)
        await embedder.embed(["search q"], query=True)

    assert sent[0].startswith("title: none | text: doc text")
    assert sent[1].startswith("task: search result | query: search q")


async def test_api_embedder_retries_429_and_respects_retry_after():
    attempts = 0
    slept = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="slow down")
        if attempts == 2:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler)
    ) as client:
        embedder = ApiEmbedder(
            "https://fake.test",
            "k",
            "gemini-embedding-001",
            dims=2,
            client=client,
            sleep=record_sleep,
        )
        vecs = await embedder.embed(["hello"])

    assert attempts == 3
    assert slept == [3.0, 4.0]
    assert vecs == [[1.0, 0.0]]


async def test_api_embedder_stops_immediately_on_401_and_404():
    for code in (401, 404):

        def handler(request: httpx.Request, status=code) -> httpx.Response:
            return httpx.Response(status, text="bad key or model")

        async with httpx.AsyncClient(
            base_url="https://fake.test", transport=httpx.MockTransport(handler)
        ) as client:
            embedder = ApiEmbedder(
                "https://fake.test", "bad", "m", dims=2, client=client, sleep=no_sleep
            )
            with pytest.raises(EmbeddingError) as exc:
                await embedder.embed(["hello"])
            assert exc.value.status == code
            assert embedder.requests == 1


async def test_api_embedder_retries_transport_errors_and_gives_up():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("timeout")

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler)
    ) as client:
        embedder = ApiEmbedder(
            "https://fake.test", "k", "m", dims=2, max_attempts=3, client=client, sleep=no_sleep
        )
        with pytest.raises(EmbeddingError, match="network: ConnectTimeout"):
            await embedder.embed(["hi"])
    assert calls == 3


async def test_api_embedder_falls_back_to_single_item_batch_on_400_or_short_reply():
    calls = 0

    def handler_400(request: httpx.Request) -> httpx.Response:
        import json

        nonlocal calls
        calls += 1
        inputs = json.loads(request.content)["input"]
        if len(inputs) > 1:
            return httpx.Response(400, text="only one item allowed")
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler_400)
    ) as client:
        embedder = ApiEmbedder(
            "https://fake.test", "k", "m", dims=2, batch=4, client=client, sleep=no_sleep
        )
        vecs = await embedder.embed(["a", "b", "c"])
    assert embedder.batch == 1
    assert len(vecs) == 3

    def handler_mismatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler_mismatch)
    ) as client:
        embedder2 = ApiEmbedder(
            "https://fake.test", "k", "m", dims=2, batch=2, client=client, sleep=no_sleep
        )
        vecs2 = await embedder2.embed(["x", "y"])
    assert embedder2.batch == 1
    assert len(vecs2) == 2


async def test_fake_embedder_ranks_matching_words_higher():
    emb = FakeEmbedder(dims=64)
    a, b, c = await emb.embed(
        ["multi stage dockerfile build", "dockerfile multi stage", "postgresql database backup"]
    )
    assert cosine(a, b) > cosine(a, c)
    assert emb.calls == 1
    assert len(emb.texts) == 3
    # Order-independent bag of words produces identical vectors.
    d1, d2 = await emb.embed(["late payment fee", "fee payment late"])
    assert math.isclose(cosine(d1, d2), 1.0, rel_tol=1e-6)


def test_build_embedder_uses_key_or_returns_none():
    no_key = Settings(app_env="ci", gemini_api_key="", embed_api_key="", _env_file=None)
    assert build_embedder(no_key) is None

    with_gem = Settings(app_env="ci", gemini_api_key="test-key", _env_file=None)
    built = build_embedder(with_gem)
    assert isinstance(built, ApiEmbedder)
    assert built.model == "gemini-embedding-001"
    assert built.dims == 768

    with_embed = Settings(
        app_env="ci",
        gemini_api_key="g",
        embed_api_key="e",
        embed_model="custom",
        embed_dims=256,
        _env_file=None,
    )
    built2 = build_embedder(with_embed)
    assert isinstance(built2, ApiEmbedder)
    assert built2.model == "custom"
    assert built2.dims == 256


async def test_token_pace_enforces_tokens_per_minute():
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    # 600 tokens/minute = 10 tokens/sec.
    pace = TokenPace(600, clock=lambda: 100.0, sleep=record_sleep)
    await pace.wait(50)  # advances _next to 105.0 without sleeping
    await pace.wait(30)  # must wait 5.0s, advances _next to 108.0
    assert slept == [pytest.approx(5.0)]


async def test_api_embedder_empty_input_and_aclose():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not be called")

    async with httpx.AsyncClient(
        base_url="https://fake.test", transport=httpx.MockTransport(handler)
    ) as client:
        embedder = ApiEmbedder("https://fake.test", "k", "m", dims=2, client=client)
        assert await embedder.embed([]) == []
        await embedder.aclose()
