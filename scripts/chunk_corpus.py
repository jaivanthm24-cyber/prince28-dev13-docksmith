"""Chunk every parsed document in Postgres under fixed, structure, or both strategies.

uv run python scripts/chunk_corpus.py                  run configured CHUNK_STRATEGY
uv run python scripts/chunk_corpus.py --strategy all   run both fixed and structure
uv run python scripts/chunk_corpus.py --force          re-chunk even if already present
"""

import argparse
import asyncio
import logging
import time

from sqlalchemy import select

from docksmith.config import get_settings
from docksmith.db.chunks import ChunkRepository
from docksmith.db.models import Document
from docksmith.db.session import make_engine, make_sessionmaker
from docksmith.ingest.chunk import STRATEGIES, chunk_pages

logger = logging.getLogger("docksmith.chunk_corpus")


async def chunk_strategy(
    sessionmaker,
    strategy: str,
    max_tokens: int,
    overlap: int,
    *,
    limit: int = 0,
    force: bool = False,
) -> dict[str, int]:
    started = time.perf_counter()
    counts = {"docs": 0, "skipped": 0, "chunks": 0, "parents": 0, "failed": 0}
    async with sessionmaker() as session:
        stmt = select(Document).where(Document.doc_type != "record").order_by(Document.id)
        if limit > 0:
            stmt = stmt.limit(limit)
        docs = list(await session.scalars(stmt))
        repo = ChunkRepository(session)
        for doc in docs:
            if not force and await repo.exists(doc.id, strategy):
                counts["skipped"] += 1
                continue
            try:
                pages = await repo.pages(doc.id)
                pieces = chunk_pages(pages, strategy, max_tokens, overlap)
                written = await repo.replace(doc, strategy, pieces)
                counts["docs"] += 1
                counts["chunks"] += written
                counts["parents"] += sum(1 for p in pieces if p.kind == "parent")
            except Exception as error:
                await session.rollback()
                counts["failed"] += 1
                logger.warning("chunking failed for %s (%s): %s", doc.external_id, strategy, error)
    counts["ms"] = round((time.perf_counter() - started) * 1000)
    return counts


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    tokens = args.tokens or settings.chunk_tokens
    overlap = args.overlap if args.overlap is not None else settings.chunk_overlap
    strategies = (
        list(STRATEGIES) if args.strategy == "all" else [args.strategy or settings.chunk_strategy]
    )

    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    try:
        for strategy in strategies:
            res = await chunk_strategy(
                sessionmaker,
                strategy,
                tokens,
                overlap,
                limit=args.limit,
                force=args.force,
            )
            print(
                f"strategy={strategy} docs={res['docs']} skipped={res['skipped']} "
                f"chunks={res['chunks']} parents={res['parents']} failed={res['failed']} "
                f"ms={res['ms']}"
            )
    finally:
        await engine.dispose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--strategy",
        choices=[*STRATEGIES, "all"],
        help="chunking strategy (default: settings.chunk_strategy)",
    )
    parser.add_argument("--tokens", type=int, help="target max tokens (default: CHUNK_TOKENS)")
    parser.add_argument(
        "--overlap", type=int, help="overlap tokens for fixed (default: CHUNK_OVERLAP)"
    )
    parser.add_argument("--limit", type=int, default=0, help="chunk at most N documents")
    parser.add_argument(
        "--force", action="store_true", help="re-chunk documents that already have chunks"
    )
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
