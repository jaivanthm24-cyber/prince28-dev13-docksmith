"""Benchmark HNSW index vs exact cosine scan: recall@10 and p95 latency across ef_search values.

uv run python eval/index_bench.py
uv run python eval/index_bench.py --ef 10 40 100 --notes NOTES.md
"""

import argparse
import asyncio
import math
import re
import sys
import time
from pathlib import Path

from sqlalchemy import func, select, text

from docksmith.config import get_settings
from docksmith.db.models import Chunk
from docksmith.db.session import make_engine, make_sessionmaker
from docksmith.ingest.embed import FakeEmbedder, build_embedder
from docksmith.retrieval.evalset import load_cases
from docksmith.retrieval.vector import search_vectors

START, END = "<!-- index_bench:start -->", "<!-- index_bench:end -->"

EXTRA_QUERIES = [
    "How do I copy build artifacts from an earlier Dockerfile stage?",
    "Reduce Python FastAPI Docker image size with slim base images",
    "Configure Buildx Kubernetes driver with multiple architectures",
    "Docker Compose healthcheck condition service_healthy depends_on",
    "Using secrets in Dockerfile RUN --mount=type=secret without baking them into layers",
    "Differences between docker build --no-cache and BuildKit cache mounts",
    "Define named volumes and driver options in compose.yaml",
    "How to use docker compose watch sync+restart for local development",
    "Rootless Docker daemon socket permissions vs container USER directive",
    "Set environment variables using env_file in Compose services",
    "Publish Compose application as an OCI artifact",
    "Configure BuildKit garbage collection and buildx du",
    "Restart policy options on-failure vs unless-stopped in Compose",
    "When to use tmpfs mount instead of bind mount in containers",
    "How ENTRYPOINT exec form handles SIGTERM on docker stop",
    "Configure GitHub Actions docker/build-push-action with GHA cache",
    "Why ADD differs from COPY for tar archive extraction and URLs",
    "Using build-args and ARG scope across multi-stage Dockerfiles",
    "Inspect container attestations and SBOM provenance flags",
    "Override Compose configuration with compose.override.yaml and include",
]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))
    return ordered[idx]


def load_benchmark_queries(eval_path: Path) -> list[str]:
    cases = load_cases(eval_path)
    seen = set()
    queries: list[str] = []
    for q in [c.q for c in cases] + EXTRA_QUERIES:
        if q not in seen:
            seen.add(q)
            queries.append(q)
    return queries


async def explain_hnsw(session, query_vec: list[float], ef_search: int, strategy: str) -> str:
    await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(ef_search)}"))
    vec_literal = "[" + ",".join(f"{x:.6f}" for x in query_vec) + "]"
    sql = text(
        """
        EXPLAIN (ANALYZE, BUFFERS)
        SELECT id, document_id
        FROM chunks
        WHERE strategy = :strategy AND kind != 'parent' AND embedding IS NOT NULL
        ORDER BY embedding <=> CAST(:vec AS vector)
        LIMIT 10
        """
    )
    rows = (await session.execute(sql, {"strategy": strategy, "vec": vec_literal})).scalars().all()
    return "\n".join(
        re.sub(r"'\[[^\]]+\]'::vector", "'[<384-dim vector>]'::vector", row) for row in rows
    )


def write_notes(path: Path, block: str) -> None:
    content = path.read_text(encoding="utf-8") if path.exists() else "# Notes\n"
    wrapped = f"{START}\n{block}\n{END}"
    if START in content and END in content:
        content = (
            content[: content.index(START)] + wrapped + content[content.index(END) + len(END) :]
        )
    else:
        content = content.rstrip("\n") + f"\n\n## D13 · HNSW Index Benchmark\n\n{wrapped}\n"
    path.write_text(content, encoding="utf-8")


async def run_benchmark(args: argparse.Namespace) -> int:
    settings = get_settings()
    queries = load_benchmark_queries(Path(args.set))

    embedder = build_embedder(settings)
    if embedder is None:
        embedder = FakeEmbedder(dims=settings.vector_dims)
    elif embedder.dims != settings.vector_dims:
        print(
            f"Warning: embedder dims ({embedder.dims}) != vector_dims ({settings.vector_dims}); "
            "using FakeEmbedder for query benchmark.",
            file=sys.stderr,
        )
        embedder = FakeEmbedder(dims=settings.vector_dims)

    query_vecs = await embedder.embed(queries, query=True)
    if hasattr(embedder, "aclose"):
        await embedder.aclose()

    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            indexed_count = (
                await session.scalar(
                    select(func.count())
                    .select_from(Chunk)
                    .where(
                        Chunk.strategy == settings.chunk_strategy,
                        Chunk.kind != "parent",
                        Chunk.embedding.is_not(None),
                    )
                )
                or 0
            )
            if indexed_count == 0:
                print("No indexed chunks found in chunks.embedding.", file=sys.stderr)
                return 1

            # Warm up Postgres shared buffers and connection state.
            await search_vectors(
                session,
                query_vecs[0],
                k=args.k,
                strategy=settings.chunk_strategy,
                ef_search=args.ef[0],
            )
            await session.commit()

            exact_sets: list[set[int]] = []
            exact_latencies: list[float] = []
            for vec in query_vecs:
                t0 = time.perf_counter()
                hits = await search_vectors(
                    session, vec, k=args.k, strategy=settings.chunk_strategy, exact=True
                )
                await session.commit()
                exact_latencies.append((time.perf_counter() - t0) * 1000)
                exact_sets.append({h["chunk_id"] for h in hits})

            rows_summary = [
                {
                    "mode": "exact (seq scan)",
                    "ef": "-",
                    "recall": 1.0,
                    "p50": percentile(exact_latencies, 0.50),
                    "p95": percentile(exact_latencies, 0.95),
                }
            ]

            for ef in args.ef:
                recalls: list[float] = []
                latencies: list[float] = []
                for vec, truth in zip(query_vecs, exact_sets, strict=True):
                    t0 = time.perf_counter()
                    hits = await search_vectors(
                        session,
                        vec,
                        k=args.k,
                        strategy=settings.chunk_strategy,
                        ef_search=ef,
                        exact=False,
                    )
                    await session.commit()
                    latencies.append((time.perf_counter() - t0) * 1000)
                    got = {h["chunk_id"] for h in hits}
                    recalls.append(len(got & truth) / len(truth) if truth else 1.0)
                rows_summary.append(
                    {
                        "mode": "hnsw",
                        "ef": str(ef),
                        "recall": sum(recalls) / len(recalls),
                        "p50": percentile(latencies, 0.50),
                        "p95": percentile(latencies, 0.95),
                    }
                )

            plan = await explain_hnsw(session, query_vecs[0], args.ef[1], settings.chunk_strategy)
            await session.commit()
    finally:
        await engine.dispose()

    lines = [
        f"Measured on `{indexed_count:,}` indexed chunks (`vector({settings.vector_dims})`, "
        f"strategy `{settings.chunk_strategy}`, `{len(queries)}` queries, `k={args.k}`):",
        "",
        f"| Mode | `hnsw.ef_search` | Recall@{args.k} | p50 (ms) | p95 (ms) |",
        "|---|---:|---:|---:|---:|",
    ]
    for r in rows_summary:
        lines.append(
            f"| {r['mode']} | {r['ef']} | {r['recall']:.1%} | {r['p50']:.1f} | {r['p95']:.1f} |"
        )
    lines += [
        "",
        f"`EXPLAIN (ANALYZE, BUFFERS)` (`hnsw.ef_search = {args.ef[1]}`):",
        "",
        "```text",
        plan,
        "```",
    ]
    report = "\n".join(lines)
    print(report)
    if args.notes:
        write_notes(Path(args.notes), report)
        print(f"\nWritten benchmark table to {args.notes}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ef", nargs="+", type=int, default=[10, 40, 100])
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--set", default="eval/retrieval_set.jsonl")
    parser.add_argument("--notes", default="")
    return asyncio.run(run_benchmark(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
