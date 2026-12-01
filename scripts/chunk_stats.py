"""Measure chunking strategies on the corpus and print random spot-check samples.

uv run python scripts/chunk_stats.py
uv run python scripts/chunk_stats.py --samples 5 --seed 42
"""

import argparse
import asyncio
import random

from sqlalchemy import func, select

from docksmith.config import get_settings
from docksmith.db.models import Chunk, Document
from docksmith.db.session import make_engine, make_sessionmaker


def percentile(sorted_vals: list[int], pct: float) -> int:
    if not sorted_vals:
        return 0
    idx = round((len(sorted_vals) - 1) * pct)
    return sorted_vals[idx]


async def gather_stats(session, strategy: str, max_tokens: int, tiny_tokens: int) -> dict:
    token_rows = list(
        await session.scalars(
            select(Chunk.tokens)
            .where(Chunk.strategy == strategy, Chunk.kind != "parent")
            .order_by(Chunk.tokens)
        )
    )
    parents = (
        await session.scalar(
            select(func.count())
            .select_from(Chunk)
            .where(Chunk.strategy == strategy, Chunk.kind == "parent")
        )
        or 0
    )
    distinct_hashes = (
        await session.scalar(
            select(func.count(func.distinct(Chunk.sha256))).where(
                Chunk.strategy == strategy, Chunk.kind != "parent"
            )
        )
        or 0
    )
    docs = (
        await session.scalar(
            select(func.count(func.distinct(Chunk.document_id))).where(
                Chunk.strategy == strategy, Chunk.kind != "parent"
            )
        )
        or 0
    )

    total = len(token_rows)
    return {
        "strategy": strategy,
        "docs": docs,
        "total": total,
        "parents": parents,
        "p10": percentile(token_rows, 0.10),
        "median": percentile(token_rows, 0.50),
        "p90": percentile(token_rows, 0.90),
        "min": token_rows[0] if token_rows else 0,
        "max": token_rows[-1] if token_rows else 0,
        "tiny": sum(1 for t in token_rows if t < tiny_tokens),
        "over": sum(1 for t in token_rows if t > max_tokens),
        "duplicates": total - distinct_hashes,
        "total_tokens": sum(token_rows),
    }


async def sample_chunks(session, strategy: str, count: int, seed: int) -> list[dict]:
    rows = (
        await session.execute(
            select(Chunk, Document.title)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.strategy == strategy, Chunk.kind != "parent")
            .order_by(Chunk.id)
        )
    ).all()
    if not rows:
        return []
    rng = random.Random(seed)
    chosen = rng.sample(rows, min(count, len(rows)))
    samples = []
    for chunk, title in chosen:
        samples.append(
            {
                "id": chunk.id,
                "document": title,
                "ordinal": chunk.ordinal,
                "pages": f"{chunk.page_no}-{chunk.page_end}",
                "headings": chunk.headings,
                "tokens": chunk.tokens,
                "doc_kind": chunk.metadata_.get("doc_kind"),
                "year": chunk.metadata_.get("year"),
                "topics": chunk.metadata_.get("topics"),
                "parent_id": chunk.parent_id,
                "text": chunk.text,
            }
        )
    return samples


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    max_tokens = args.max_tokens or settings.chunk_tokens
    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            strategies = [args.strategy] if args.strategy else ["fixed", "structure"]
            print(
                "| Strategy | Docs | Chunks | Parents | p10 | Median | p90 | Max | "
                f"Tiny (<{args.tiny}) | Over (>{max_tokens}) | Exact Duplicates |"
            )
            print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
            for strat in strategies:
                st = await gather_stats(session, strat, max_tokens, args.tiny)
                print(
                    f"| {st['strategy']} | {st['docs']} | {st['total']:,} | {st['parents']:,} | "
                    f"{st['p10']} | {st['median']} | {st['p90']} | {st['max']} | "
                    f"{st['tiny']} | {st['over']} | {st['duplicates']} |"
                )
            if args.samples > 0:
                for strat in strategies:
                    print(f"\n=== {args.samples} Random Samples ({strat}) ===")
                    for idx, item in enumerate(
                        await sample_chunks(session, strat, args.samples, args.seed), start=1
                    ):
                        print(
                            f"\n[{strat} #{idx}] id={item['id']} doc={item['document']!r} "
                            f"ord={item['ordinal']} pages={item['pages']} tokens={item['tokens']} "
                            f"headings={item['headings']} kind={item['doc_kind']} "
                            f"year={item['year']} parent_id={item['parent_id']}"
                        )
                        print("-" * 60)
                        print(item["text"])
                        print("-" * 60)
    finally:
        await engine.dispose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--strategy", choices=["fixed", "structure"])
    parser.add_argument("--max-tokens", type=int, help="limit to count over-limit chunks")
    parser.add_argument("--tiny", type=int, default=50, help="tiny chunk token threshold")
    parser.add_argument("--samples", type=int, default=0, help="print N random chunks per strategy")
    parser.add_argument("--seed", type=int, default=42, help="random seed for sampling")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
