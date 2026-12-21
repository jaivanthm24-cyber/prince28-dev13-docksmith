"""Vector similarity retrieval over pgvector HNSW-indexed chunks with metadata filtering."""

import json
from typing import Any

from sqlalchemy import Text, bindparam, cast, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from docksmith.db.models import Chunk, Document
from docksmith.db.repository import FILTER_KEY, _value_candidates

ALLOWED_SECTION_FILTERS = ("doc_section", "section")


def parse_filters(
    raw_filters: list[str] | str | None = None,
    extra_params: dict[str, str] | None = None,
) -> dict[str, str]:
    """Parse `?filters=...` (JSON, `k:v,k2:v2`, or repeated params) and direct query params."""
    parsed: dict[str, str] = {}
    items = [raw_filters] if isinstance(raw_filters, str) else list(raw_filters or [])

    for entry in items:
        chunk = entry.strip()
        if not chunk:
            continue
        if chunk.startswith("{"):
            try:
                loaded = json.loads(chunk)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in filters: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError("JSON filters must be an object mapping key -> value.")
            for k, v in loaded.items():
                key = str(k).strip()
                if not FILTER_KEY.match(key):
                    raise ValueError(f"Invalid filter name: {key}")
                parsed[key] = str(v).strip()
            continue

        for part in chunk.split(","):
            part = part.strip()
            if not part:
                continue
            sep = ":" if ":" in part else ("=" if "=" in part else "")
            if not sep:
                raise ValueError(f"Invalid filter '{part}'; expected key:value or JSON object.")
            k, _, v = part.partition(sep)
            key, val = k.strip(), v.strip()
            if not FILTER_KEY.match(key) or not val:
                raise ValueError(f"Invalid filter pair: {part!r}")
            parsed[key] = val

    for k, v in (extra_params or {}).items():
        if not FILTER_KEY.match(k):
            raise ValueError(f"Invalid filter name: {k}")
        if v.strip():
            parsed[k] = v.strip()

    return parsed


def _apply_filter_clause(stmt, key: str, value: str):
    candidates = _value_candidates(value)
    if key in ALLOWED_SECTION_FILTERS:
        clauses = [
            *(Chunk.metadata_.contains({"doc_section": cand}) for cand in candidates),
            *(Chunk.metadata_.contains({"section": cand}) for cand in candidates),
            Chunk.metadata_["section_path"].astext.ilike(f"%{value}%"),
            cast(Chunk.headings, Text).ilike(f"%{value}%"),
        ]
        return stmt.where(or_(*clauses))

    if key == "topic":
        clauses = [
            *(Chunk.metadata_.contains({"topic": cand}) for cand in candidates),
            *(Chunk.metadata_.contains({"topics": cand}) for cand in candidates),
        ]
        return stmt.where(or_(*clauses))

    return stmt.where(or_(*(Chunk.metadata_.contains({key: cand}) for cand in candidates)))


def apply_chunk_filters(stmt, filters: dict[str, str] | None):
    """Attach JSONB / heading metadata filters onto a Chunk select query."""
    for key, value in (filters or {}).items():
        stmt = _apply_filter_clause(stmt, key, value)
    return stmt


async def sync_chunk_embeddings(
    session: AsyncSession,
    model: str,
    dims: int,
    *,
    strategy: str = "structure",
    document_id: int | None = None,
    overwrite: bool = False,
) -> int:
    """Populate `chunks.embedding` from cached vectors in `embedding_cache`."""
    where_extra = "" if overwrite else "AND c.embedding IS NULL"
    doc_filter = "AND c.document_id = :doc_id" if document_id is not None else ""
    sql = text(
        f"""
        UPDATE chunks c
        SET embedding = ec.vector::vector
        FROM embedding_cache ec
        WHERE c.sha256 = ec.sha256
          AND ec.model = :model
          AND ec.dims = :dims
          AND c.strategy = :strategy
          AND c.kind != 'parent'
          {where_extra}
          {doc_filter}
        """
    )
    params: dict[str, Any] = {"model": model, "dims": dims, "strategy": strategy}
    if document_id is not None:
        params["doc_id"] = document_id
    res = await session.execute(sql.bindparams(*(bindparam(k) for k in params)), params)
    await session.commit()
    return res.rowcount or 0


def _format_hit(chunk: Chunk, title: str, source_url: str | None, distance: float) -> dict:
    meta = chunk.metadata_ or {}
    return {
        "chunk_id": chunk.id,
        "document_id": meta.get("external_id") or chunk.document_id,
        "title": title,
        "source_url": source_url,
        "page_no": chunk.page_no,
        "page_end": chunk.page_end,
        "headings": chunk.headings,
        "section": meta.get("section_path") or " > ".join(chunk.headings),
        "product": meta.get("product", []),
        "topic": meta.get("topic", []),
        "topics": meta.get("topics", []),
        "doc_kind": meta.get("doc_kind"),
        "text": chunk.text,
        "score": round(1.0 - float(distance), 4),
        "parent_id": chunk.parent_id,
    }


async def search_vectors(
    session: AsyncSession,
    query_vector: list[float],
    *,
    k: int = 10,
    filters: dict[str, str] | None = None,
    strategy: str = "structure",
    ef_search: int = 40,
    exact: bool = False,
) -> list[dict[str, Any]]:
    """Run cosine vector search via pgvector HNSW (or exact scan when `exact=True`)."""
    if exact:
        await session.execute(text("SET LOCAL enable_indexscan = off"))
        await session.execute(text("SET LOCAL enable_bitmapscan = off"))
    else:
        await session.execute(text(f"SET LOCAL hnsw.ef_search = {max(1, int(ef_search))}"))

    distance = Chunk.embedding.cosine_distance(query_vector).label("distance")
    stmt = (
        select(Chunk, Document.external_id, Document.title, Document.source_url, distance)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            Chunk.embedding.is_not(None),
        )
    )
    stmt = apply_chunk_filters(stmt, filters)
    stmt = stmt.order_by(distance).limit(k)

    rows = (await session.execute(stmt)).all()
    hits = []
    for chunk, ext_id, title, url, dist in rows:
        item = _format_hit(chunk, title, url, float(dist))
        item["document_id"] = ext_id
        hits.append(item)
    return hits


class VectorSearchRepository:
    """Session-backed repository for vector search endpoints."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def search(
        self,
        query_vector: list[float],
        *,
        k: int = 10,
        filters: dict[str, str] | None = None,
        strategy: str = "structure",
        ef_search: int = 40,
    ) -> list[dict[str, Any]]:
        return await search_vectors(
            self.session,
            query_vector,
            k=k,
            filters=filters,
            strategy=strategy,
            ef_search=ef_search,
        )
