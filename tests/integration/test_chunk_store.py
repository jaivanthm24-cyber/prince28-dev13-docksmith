"""Chunk storage and worker integration against a real Postgres database."""

from typing import Literal

import pytest
from pydantic import BaseModel
from sqlalchemy import func, select

from docksmith.config import Settings
from docksmith.db.chunks import ChunkRepository
from docksmith.db.ingest_jobs import IngestRepository
from docksmith.db.models import Chunk, Document, IngestJob, Page, ParseFailure
from docksmith.db.session import make_engine, make_sessionmaker
from docksmith.ingest.chunk import chunk_pages
from docksmith.llm.gateway import FakeLLM, LLMGateway
from docksmith.workers.ingest import Pace, ingest_document


class Notice(BaseModel):
    kind: Literal["circular", "guideline"]
    topics: list[str]


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def db(database_url):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    async with sessionmaker() as session:
        for table in (Chunk, Document, ParseFailure, IngestJob):
            await session.execute(table.__table__.delete())
        await session.commit()
    yield settings, sessionmaker
    await engine.dispose()


async def test_chunk_repository_replace_is_idempotent_and_links_parents(db):
    _, sessionmaker = db
    async with sessionmaker() as session:
        doc = Document(
            external_id="f-chunktest01",
            title="BuildKit Guide",
            doc_type="text",
            sha256="a" * 64,
            metadata_={"source": "docker-docs", "year": 2024, "topics": ["buildkit"]},
            pages=[
                Page(
                    page_no=1,
                    text=(
                        "# BuildKit\n\n"
                        + "\n\n".join(
                            f"Section paragraph {i}: " + ("cache mount detail " * 14)
                            for i in range(6)
                        )
                    ),
                    headings=[],
                ),
                Page(
                    page_no=2,
                    text="## Usage\n\nPass --mount=type=cache in RUN steps.",
                    headings=["BuildKit"],
                ),
            ],
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

        repo = ChunkRepository(session)
        assert not await repo.exists(doc.id, "structure")
        pages = await repo.pages(doc.id)
        pieces = chunk_pages(pages, strategy="structure", max_tokens=100, overlap=0)

        written1 = await repo.replace(doc, "structure", pieces)
        assert written1 >= 3
        assert await repo.exists(doc.id, "structure")

        # Re-running replace is transactional and produces zero duplicates.
        written2 = await repo.replace(doc, "structure", pieces)
        assert written2 == written1

        rows = list(
            await session.scalars(
                select(Chunk)
                .where(Chunk.document_id == doc.id, Chunk.strategy == "structure")
                .order_by(Chunk.ordinal)
            )
        )
        leafs = [r for r in rows if r.kind == "chunk"]
        parents = [r for r in rows if r.kind == "parent"]
        assert len(leafs) == written1
        assert len(parents) >= 1
        assert [c.ordinal for c in leafs] == list(range(len(leafs)))
        assert any(c.parent_id in {p.id for p in parents} for c in leafs)
        for c in leafs:
            assert c.metadata_["year"] == 2024
            assert c.metadata_["topics"] == ["buildkit"]
            assert c.tokens > 0
            assert len(c.sha256) == 64

        # Refreshing document metadata updates existing chunks.
        doc.metadata_ = {**doc.metadata_, "year": 2025}
        await session.commit()
        await repo.refresh_metadata(doc)
        refreshed = list(await session.scalars(select(Chunk).where(Chunk.document_id == doc.id)))
        assert all(c.metadata_["year"] == 2025 for c in refreshed)


async def test_worker_chunks_even_when_metadata_extraction_fails(db, tmp_path):
    settings, sessionmaker = db
    md_file = tmp_path / "cache.md"
    md_file.write_text(
        "# Build Cache\n\nOrder Dockerfile instructions from least to most frequently changing.",
        encoding="utf-8",
    )
    record = {
        "url": "https://x.test/cache.md",
        "source": "x",
        "licence": "CC BY 4.0",
        "via": "http",
        "path": str(md_file),
        "sha256": "b" * 64,
        "status": "downloaded",
    }
    async with sessionmaker() as session:
        _, (item_id,) = await IngestRepository(session).create([record])

    llm = FakeLLM()
    llm.script = ["not valid json"] * 3
    ctx = {
        "settings": settings,
        "sessionmaker": sessionmaker,
        "http": None,
        "pace": Pace(6000, sleep=no_sleep),
        "gateway": LLMGateway([llm], sleep=no_sleep),
        "extract": {"schema": Notice, "prompt": "Fill.", "version": "extract_v1", "chars": 2000},
    }
    assert await ingest_document(ctx, item_id) == "failed"

    async with sessionmaker() as session:
        chunks_count = await session.scalar(select(func.count()).select_from(Chunk))
        assert chunks_count >= 1
