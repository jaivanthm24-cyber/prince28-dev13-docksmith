"""Embedding cache integration against real PostgreSQL: embed once, cache-hit forever."""

import pytest
from sqlalchemy import func, select

from docksmith.config import Settings
from docksmith.db.chunks import ChunkRepository
from docksmith.db.models import Chunk, Document, EmbeddingCache, Page
from docksmith.db.session import make_engine, make_sessionmaker
from docksmith.ingest.chunk import chunk_pages
from docksmith.ingest.embed import FakeEmbedder, cache_counts, cosine, embed_chunks
from docksmith.retrieval.evalset import Case, first_hit, summarise


@pytest.fixture
async def db(database_url):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    async with sessionmaker() as session:
        for table in (EmbeddingCache, Chunk, Document):
            await session.execute(table.__table__.delete())
        await session.commit()
    yield settings, sessionmaker
    await engine.dispose()


async def _seed_docs(session) -> None:
    doc1 = Document(
        external_id="f-emb01",
        title="Multi-stage builds",
        doc_type="text",
        sha256="1" * 64,
        metadata_={"source": "docker"},
        pages=[
            Page(
                page_no=1,
                text="## Builds\n\nUse multi-stage builds to reduce image size.",
                headings=[],
            ),
            Page(
                page_no=2,
                text="## Cache\n\nOrder Dockerfile layers from stable to volatile.",
                headings=["Builds"],
            ),
        ],
    )
    doc2 = Document(
        external_id="f-emb02",
        title="Duplicate boilerplate test",
        doc_type="text",
        sha256="2" * 64,
        metadata_={"source": "docker"},
        # Exact same text on a second document shares sha256 and should embed only once.
        pages=[
            Page(
                page_no=1,
                text="## Builds\n\nUse multi-stage builds to reduce image size.",
                headings=[],
            ),
        ],
    )
    session.add_all([doc1, doc2])
    await session.commit()
    repo = ChunkRepository(session)
    for doc in (doc1, doc2):
        pieces = chunk_pages(await repo.pages(doc.id), "structure", 400, 0)
        await repo.replace(doc, "structure", pieces)


async def test_embed_chunks_caches_by_sha_and_skips_second_run(db):
    _, sessionmaker = db
    async with sessionmaker() as session:
        await _seed_docs(session)
        embedder = FakeEmbedder(model="model-a", dims=16)

        before = await cache_counts(session, embedder, "structure")
        assert before["texts"] == 2  # 3 chunks total, 2 distinct hashes
        assert before["missing"] == 2

        first = await embed_chunks(session, embedder, "structure", batch=16)
        assert first["embedded"] == 2
        assert first["batches"] == 1
        assert embedder.calls == 1

        # Second run is a 100% cache hit: zero API calls.
        second = await embed_chunks(session, embedder, "structure", batch=16)
        assert second == {"embedded": 0, "tokens": 0, "batches": 0}
        assert embedder.calls == 1

        after = await cache_counts(session, embedder, "structure")
        assert after == {"texts": 2, "cached": 2, "missing": 0}


async def test_different_models_or_dims_keep_separate_cache_rows(db):
    _, sessionmaker = db
    async with sessionmaker() as session:
        await _seed_docs(session)
        m_a = FakeEmbedder(model="model-a", dims=16)
        m_b = FakeEmbedder(model="model-b", dims=16)
        m_a_small = FakeEmbedder(model="model-a", dims=8)

        await embed_chunks(session, m_a, "structure")
        await embed_chunks(session, m_b, "structure")
        await embed_chunks(session, m_a_small, "structure")

        total_rows = await session.scalar(select(func.count()).select_from(EmbeddingCache))
        assert total_rows == 6  # 2 unique texts x 3 (model, dims) combinations
        assert m_a.calls == 1 and m_b.calls == 1 and m_a_small.calls == 1


async def test_embed_chunks_respects_limit_and_resumes(db):
    _, sessionmaker = db
    async with sessionmaker() as session:
        await _seed_docs(session)
        embedder = FakeEmbedder(model="resume-model", dims=16)

        part1 = await embed_chunks(session, embedder, "structure", batch=1, limit=1)
        assert part1["embedded"] == 1
        assert (await cache_counts(session, embedder, "structure"))["missing"] == 1

        part2 = await embed_chunks(session, embedder, "structure", batch=1)
        assert part2["embedded"] == 1
        assert (await cache_counts(session, embedder, "structure"))["missing"] == 0


async def test_load_vectors_and_exact_cosine_retrieval(db):
    from scripts.compare_embeddings import load_vectors, top

    _, sessionmaker = db
    async with sessionmaker() as session:
        await _seed_docs(session)
        embedder = FakeEmbedder(model="rank-model", dims=32)
        await embed_chunks(session, embedder, "structure")

        rows = await load_vectors(session, embedder, "structure")
        assert len(rows) == 3  # 3 leaf chunks across doc1 and doc2

        [q_vec] = await embedder.embed(["order dockerfile layers volatile"], query=True)
        hits = top(q_vec, rows, k=2)
        assert len(hits) == 2
        assert cosine(q_vec, rows[0][1]) is not None
        case = Case(q="cache layers", expect=[{"doc": "Multi-stage", "page": 2}])
        rank = first_hit(case, hits)
        assert rank == 1
        assert summarise([rank], 5) == {"hit": 1.0, "mrr": 1.0}
