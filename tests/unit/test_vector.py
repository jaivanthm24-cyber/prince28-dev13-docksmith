"""Unit tests for filter parsing and SQLAlchemy chunk filter construction."""

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from docksmith.db.models import Chunk
from docksmith.retrieval.vector import apply_chunk_filters, parse_filters


def test_parse_filters_supports_pairs_json_and_extra_params():
    assert parse_filters(["product:build,topic:docker"], {"doc_section": "Overview"}) == {
        "product": "build",
        "topic": "docker",
        "doc_section": "Overview",
    }
    assert parse_filters('{"product": "compose", "year": 2024}') == {
        "product": "compose",
        "year": "2024",
    }
    assert parse_filters(["product=engine", "topic=storage"]) == {
        "product": "engine",
        "topic": "storage",
    }


def test_parse_filters_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="expected key:value"):
        parse_filters(["missing_separator"])
    with pytest.raises(ValueError, match="Invalid filter pair"):
        parse_filters(["bad-key:value"])
    with pytest.raises(ValueError, match="Invalid JSON"):
        parse_filters("{not-json")
    with pytest.raises(ValueError, match="object"):
        parse_filters('["list"]')
    with pytest.raises(ValueError, match="Invalid filter name"):
        parse_filters(None, {"1bad": "val"})


def test_apply_chunk_filters_generates_jsonb_and_section_predicates():
    stmt = apply_chunk_filters(
        select(Chunk),
        {"product": "build", "topic": "docker", "doc_section": "Overview"},
    )
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "chunks.metadata @>" in compiled
    assert "chunks.metadata ->>" in compiled
    assert "chunks.headings" in compiled
