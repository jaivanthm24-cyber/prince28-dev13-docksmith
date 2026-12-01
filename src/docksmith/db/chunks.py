"""Transactional storage and queries for document chunks."""

import logging
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from docksmith.db.models import Chunk, Document, Page
from docksmith.ingest.chunk import ChunkPiece

logger = logging.getLogger("docksmith.chunks")


def chunk_metadata(document: Document, headings: list[str] | None = None) -> dict:
    """Denormalised metadata copied from the document onto every chunk for filtered search."""
    meta = dict(document.metadata_ or {})
    if headings is not None:
        meta["section_path"] = " > ".join(headings)
    return meta


class ChunkRepository:
    """All SQL operations for the chunks table."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def pages(self, document_id: int) -> list[Page]:
        """Return all parsed pages for a document in page order."""
        stmt = select(Page).where(Page.document_id == document_id).order_by(Page.page_no)
        return list(await self.session.scalars(stmt))

    async def exists(self, document_id: int, strategy: str) -> bool:
        """Whether leaf chunks already exist for this document and strategy."""
        stmt = (
            select(Chunk.id)
            .where(
                Chunk.document_id == document_id,
                Chunk.strategy == strategy,
                Chunk.kind != "parent",
            )
            .limit(1)
        )
        return (await self.session.scalar(stmt)) is not None

    async def replace(
        self,
        document: Document,
        strategy: str,
        pieces: Sequence[ChunkPiece],
    ) -> int:
        """Atomically replace all chunks for (document, strategy) in one transaction."""
        # Delete child chunks first so self-referential parent_id FKs clear cleanly.
        await self.session.execute(
            delete(Chunk).where(
                Chunk.document_id == document.id,
                Chunk.strategy == strategy,
                Chunk.parent_id.is_not(None),
            )
        )
        await self.session.execute(
            delete(Chunk).where(
                Chunk.document_id == document.id,
                Chunk.strategy == strategy,
            )
        )

        leaves = [p for p in pieces if p.kind != "parent"]
        parents = [p for p in pieces if p.kind == "parent"]

        parent_rows: list[Chunk] = []
        base_parent_ordinal = len(leaves)
        for idx, piece in enumerate(parents):
            parent_rows.append(
                Chunk(
                    document_id=document.id,
                    strategy=strategy,
                    kind="parent",
                    ordinal=base_parent_ordinal + idx,
                    page_no=piece.page_no,
                    page_end=piece.page_end,
                    headings=piece.headings,
                    metadata_=chunk_metadata(document, piece.headings),
                    text=piece.text,
                    tokens=piece.tokens,
                    sha256=piece.sha256,
                    parent_id=None,
                )
            )
        if parent_rows:
            self.session.add_all(parent_rows)
            await self.session.flush()

        leaf_rows: list[Chunk] = []
        for idx, piece in enumerate(leaves):
            parent_id = (
                parent_rows[piece.parent_group].id
                if piece.parent_group is not None and 0 <= piece.parent_group < len(parent_rows)
                else None
            )
            leaf_rows.append(
                Chunk(
                    document_id=document.id,
                    strategy=strategy,
                    kind="chunk",
                    ordinal=idx,
                    page_no=piece.page_no,
                    page_end=piece.page_end,
                    headings=piece.headings,
                    metadata_=chunk_metadata(document, piece.headings),
                    text=piece.text,
                    tokens=piece.tokens,
                    sha256=piece.sha256,
                    parent_id=parent_id,
                )
            )
        if leaf_rows:
            self.session.add_all(leaf_rows)

        await self.session.commit()
        return len(leaf_rows)

    async def refresh_metadata(self, document: Document) -> None:
        """Keep denormalised document metadata synced on existing chunks after extraction."""
        rows = list(
            await self.session.scalars(select(Chunk).where(Chunk.document_id == document.id))
        )
        if not rows:
            return
        for row in rows:
            row.metadata_ = chunk_metadata(document, row.headings)
        await self.session.commit()
