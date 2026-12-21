"""Real pgvector HNSW index, filtered vector search, and /v1/search API integration tests."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from docksmith.api.deps import get_embedder
from docksmith.api.main import create_app
from docksmith.config import Settings
from docksmith.db.chunks import ChunkRepository
from docksmith.db.models import Chunk, Document, EmbeddingCache, Page
from docksmith.db.session import make_engine, make_sessionmaker
from docksmith.ingest.chunk import chunk_pages
from docksmith.ingest.embed import FakeEmbedder, embed_chunks
from docksmith.retrieval.vector import search_vectors, sync_chunk_embeddings


@pytest.fixture
async def vector_world(database_url):
    settings = Settings(app_env="ci", database_url=database_url, vector_dims=384, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-pgvec", dims=384)

    async with sessionmaker() as session:
        for table in (EmbeddingCache, Chunk, Document):
            await session.execute(table.__table__.delete())
        await session.commit()

        d1 = Document(
            external_id="f-vec-build",
            title="Multi-stage Dockerfiles",
            source_url="https://docs.docker.com/build/building/multi-stage/",
            doc_type="text",
            sha256="c" * 64,
            metadata_={
                "doc_kind": "tutorial",
                "product": ["build"],
                "topic": ["optimization", "containerization"],
                "topics": ["multi-stage", "dockerfile"],
                "section": ["Multi-stage builds"],
            },
            pages=[
                Page(
                    page_no=1,
                    text=(
                        "# Multi-stage builds\n\n"
                        "Multi-stage builds copy binaries into a tiny alpine runtime image."
                    ),
                    headings=[],
                ),
            ],
        )
        d2 = Document(
            external_id="f-vec-compose",
            title="Compose Storage Volumes",
            source_url="https://docs.docker.com/compose/storage/",
            doc_type="text",
            sha256="d" * 64,
            metadata_={
                "doc_kind": "reference",
                "product": ["compose"],
                "topic": ["storage"],
                "topics": ["volumes", "bind-mounts"],
                "section": ["Volumes Overview"],
            },
            pages=[
                Page(
                    page_no=1,
                    text=(
                        "# Volumes Overview\n\n"
                        "Named volumes persist database state outside container lifecycles."
                    ),
                    headings=[],
                ),
            ],
        )
        session.add_all([d1, d2])
        await session.commit()

        repo = ChunkRepository(session)
        for doc in (d1, d2):
            pieces = chunk_pages(await repo.pages(doc.id), "structure", 400, 0)
            await repo.replace(doc, "structure", pieces)

        await embed_chunks(session, embedder, "structure")
        synced = await sync_chunk_embeddings(session, embedder.model, 384, strategy="structure")
        assert synced == 2

    yield settings, sessionmaker, embedder
    await engine.dispose()


async def test_hnsw_index_exists_and_search_vectors_filters_accurately(vector_world):
    _, sessionmaker, embedder = vector_world
    async with sessionmaker() as session:
        indexes = (
            await session.execute(
                text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'chunks'")
            )
        ).all()
        idx_map = {name: defn for name, defn in indexes}
        assert "ix_chunks_embedding_hnsw" in idx_map
        assert "USING hnsw" in idx_map["ix_chunks_embedding_hnsw"]

        [q_vec] = await embedder.embed(["multi-stage builds alpine runtime image"], query=True)
        hits = await search_vectors(session, q_vec, k=5, ef_search=40)
        assert len(hits) == 2
        assert hits[0]["document_id"] == "f-vec-build"
        assert hits[0]["score"] >= hits[1]["score"]

        # Filter by product=compose returns only the Compose volume chunk.
        filtered_product = await search_vectors(session, q_vec, k=5, filters={"product": "compose"})
        assert [h["document_id"] for h in filtered_product] == ["f-vec-compose"]

        # Filter by topic matching both topic and topics keys.
        filtered_topic = await search_vectors(session, q_vec, k=5, filters={"topic": "volumes"})
        assert [h["document_id"] for h in filtered_topic] == ["f-vec-compose"]

        # Filter by doc_section matching section_path / section.
        filtered_section = await search_vectors(
            session, q_vec, k=5, filters={"doc_section": "Volumes Overview"}
        )
        assert [h["document_id"] for h in filtered_section] == ["f-vec-compose"]


def test_get_v1_search_endpoint_against_real_pgvector(vector_world):
    settings, _, embedder = vector_world
    app = create_app(settings)
    app.dependency_overrides[get_embedder] = lambda: embedder
    with TestClient(app) as client:
        resp = client.get(
            "/v1/search",
            params={
                "q": "tiny alpine runtime image",
                "filters": "product:build,topic:optimization,doc_section:Multi-stage",
                "k": 5,
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["items"][0]["document_id"] == "f-vec-build"
    assert data["items"][0]["page_no"] == 1
