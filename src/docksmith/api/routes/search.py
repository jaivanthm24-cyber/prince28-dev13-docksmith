"""Semantic vector search endpoint over indexed chunks with metadata filtering."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

from docksmith.api.deps import EmbedderDep, SearchDep, SettingsDep
from docksmith.ingest.embed import EmbeddingError
from docksmith.retrieval.vector import parse_filters

router = APIRouter(prefix="/search", tags=["search"])

RESERVED_PARAMS = {"q", "filters", "k", "ef_search"}


@router.get("")
async def search_chunks(
    request: Request,
    settings: SettingsDep,
    embedder: EmbedderDep,
    repo: SearchDep,
    q: Annotated[str, Query(min_length=1, max_length=500)],
    filters: Annotated[list[str] | None, Query()] = None,
    product: Annotated[str | None, Query(max_length=80)] = None,
    topic: Annotated[str | None, Query(max_length=80)] = None,
    doc_section: Annotated[str | None, Query(max_length=120)] = None,
    k: Annotated[int, Query(ge=1, le=50)] = 10,
    ef_search: Annotated[int | None, Query(ge=1, le=1000)] = None,
) -> dict:
    """Search HNSW-indexed chunks by semantic similarity, optionally filtered by metadata."""
    extra = {
        key: val
        for key, val in request.query_params.items()
        if key not in RESERVED_PARAMS and val.strip()
    }
    if product:
        extra["product"] = product
    if topic:
        extra["topic"] = topic
    if doc_section:
        extra["doc_section"] = doc_section

    try:
        parsed_filters = parse_filters(filters, extra)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        [query_vector] = await embedder.embed([q], query=True)
    except EmbeddingError as exc:
        raise HTTPException(status_code=502, detail=f"Embedding failed: {exc}") from exc

    if len(query_vector) != settings.vector_dims:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Embedder produced {len(query_vector)} dimensions; "
                f"index requires {settings.vector_dims}."
            ),
        )

    effective_ef = ef_search or settings.hnsw_ef_search
    items = await repo.search(
        query_vector,
        k=k,
        filters=parsed_filters,
        strategy=settings.chunk_strategy,
        ef_search=effective_ef,
    )
    return {
        "q": q,
        "filters": parsed_filters,
        "k": k,
        "ef_search": effective_ef,
        "count": len(items),
        "items": items,
    }
