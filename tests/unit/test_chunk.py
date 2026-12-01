"""Unit tests for fixed and structure-aware chunking strategies."""

import hashlib
from dataclasses import dataclass, field

import pytest

from docksmith.ingest.chunk import chunk_pages
from docksmith.llm.gateway import estimate_tokens


@dataclass
class FakePage:
    page_no: int
    text: str
    headings: list[str] = field(default_factory=list)


def test_fixed_chunking_respects_size_overlap_and_preserves_all_words():
    words = [f"word{i:03d}" for i in range(180)]
    pages = [
        FakePage(1, " ".join(words[:90]), ["Docs"]),
        FakePage(2, " ".join(words[90:]), ["Docs"]),
    ]
    pieces = chunk_pages(pages, strategy="fixed", max_tokens=80, overlap=20)
    assert len(pieces) >= 3
    for p in pieces:
        assert p.kind == "chunk"
        assert p.tokens <= 80
        assert p.tokens == estimate_tokens(p.text)
        assert p.sha256 == hashlib.sha256(p.text.encode("utf-8")).hexdigest()
        assert p.page_no >= 1
        assert p.page_end >= p.page_no

    # Zero lost words across chunks.
    combined = " ".join(p.text for p in pieces)
    for w in words:
        assert w in combined

    # Adjacent chunks carry overlapping words.
    tail_tokens = pieces[0].text.split()[-5:]
    assert any(t in pieces[1].text for t in tail_tokens)
    # At least one chunk spans across page 1 -> page 2 or pages end at 2.
    assert max(p.page_end for p in pieces) == 2


def test_fixed_chunking_handles_mega_token_and_empty_pages():
    mega = "A" * 500
    pieces = chunk_pages(
        [FakePage(1, "   "), FakePage(2, mega, ["Raw"])],
        strategy="fixed",
        max_tokens=40,
        overlap=8,
    )
    assert len(pieces) >= 3
    assert all(p.tokens <= 40 for p in pieces)
    assert "".join(p.text for p in pieces) == mega
    assert chunk_pages([FakePage(1, "\n\n  ")], strategy="fixed") == []


def test_structure_chunking_tracks_headings_and_ignores_hashes_in_code():
    md = (
        "# Compose\n\n"
        "Compose defines multi-container applications in YAML.\n\n"
        "## Services\n\n"
        "```yaml\n"
        "# this comment inside code must not become a heading\n"
        "services:\n"
        "  web:\n"
        "    image: python:3.12-slim\n"
        "```\n\n"
        "### Ports\n\n"
        "Publish ports using short or long syntax."
    )
    pieces = chunk_pages([FakePage(1, md)], strategy="structure", max_tokens=40, overlap=0)
    leafs = [p for p in pieces if p.kind == "chunk"]
    assert any(
        p.headings == ["Compose", "Services"] and "image: python:3.12-slim" in p.text for p in leafs
    )
    assert all(
        "this comment inside code must not become a heading" not in p.headings for p in leafs
    )
    assert any(p.headings == ["Compose", "Services", "Ports"] for p in leafs)


def test_structure_keeps_table_whole_up_to_3x_and_repeats_header_when_giant():
    medium_rows = "\n".join(f"| flag_{i} | value_{i} description text |" for i in range(18))
    medium_table = f"## Flags\n\n| Flag | Meaning |\n|---|---|\n{medium_rows}"
    pieces = chunk_pages(
        [FakePage(1, medium_table)], strategy="structure", max_tokens=100, overlap=0
    )
    leafs = [p for p in pieces if p.kind == "chunk"]
    assert len(leafs) == 1
    assert "| Flag | Meaning |" in leafs[0].text
    assert "| flag_17 |" in leafs[0].text

    giant_rows = "\n".join(
        f"| cmd_{i:02d} | verbose explanation for command {i:02d} |" for i in range(60)
    )
    giant_table = f"## CLI\n\n| Command | Description |\n|---|---|\n{giant_rows}"
    pieces_giant = chunk_pages(
        [FakePage(1, giant_table)], strategy="structure", max_tokens=80, overlap=0
    )
    giant_leafs = [p for p in pieces_giant if p.kind == "chunk"]
    assert len(giant_leafs) > 1
    for leaf in giant_leafs:
        assert "| Command | Description |" in leaf.text
        assert "|---|---|" in leaf.text


def test_structure_splits_long_lists_between_items_and_long_paragraphs_between_sentences():
    long_list = "## Checklist\n\n" + "\n".join(
        f"- Item {i}: Always verify your image layer cache before pushing." for i in range(15)
    )
    list_pieces = chunk_pages(
        [FakePage(1, long_list)], strategy="structure", max_tokens=70, overlap=0
    )
    list_leafs = [p for p in list_pieces if p.kind == "chunk"]
    assert len(list_leafs) >= 3
    for leaf in list_leafs[1:]:
        assert leaf.text.lstrip().startswith("- Item ")

    long_para = "## Caching\n\n" + " ".join(
        f"Sentence {i} explains how BuildKit mounts speed up pip installs." for i in range(18)
    )
    para_pieces = chunk_pages(
        [FakePage(1, long_para)], strategy="structure", max_tokens=70, overlap=0
    )
    para_leafs = [p for p in para_pieces if p.kind == "chunk"]
    assert len(para_leafs) >= 3
    for leaf in para_leafs[:-1]:
        assert leaf.text.rstrip().endswith(".")


def test_structure_merges_tiny_fragments_and_creates_parents():
    sections = ["## Build"]
    for i in range(6):
        sections.append(f"Paragraph {i}: " + "word " * 45 + "end.")
    sections.append("Tiny end.")
    doc = "\n\n".join(sections)

    pieces = chunk_pages([FakePage(1, doc)], strategy="structure", max_tokens=120, overlap=0)
    leafs = [p for p in pieces if p.kind == "chunk"]
    parents = [p for p in pieces if p.kind == "parent"]

    # Tiny tail scrap should merge into the preceding unit instead of remaining < 40 tokens.
    assert "Tiny end." in leafs[-1].text
    assert all(p.tokens >= 20 for p in leafs)
    # Multi-chunk section produces at least one parent chunk with linked children.
    assert len(parents) >= 1
    linked = [p for p in leafs if p.parent_group is not None]
    assert len(linked) >= 2


def test_structure_splits_oversized_code_block_with_valid_fences():
    code_lines = "\n".join(
        f"RUN echo 'building layer number {i:02d} with flags'" for i in range(45)
    )
    md = f"## Layers\n\n```dockerfile\n{code_lines}\n```"
    pieces = chunk_pages([FakePage(1, md)], strategy="structure", max_tokens=60, overlap=0)
    leafs = [p for p in pieces if p.kind == "chunk"]
    assert len(leafs) > 1
    for leaf in leafs:
        assert leaf.text.count("```") >= 2


def test_chunk_pages_validates_arguments():
    pages = [FakePage(1, "hello world")]
    with pytest.raises(ValueError, match="strategy"):
        chunk_pages(pages, strategy="unknown")
    with pytest.raises(ValueError, match="max_tokens"):
        chunk_pages(pages, strategy="fixed", max_tokens=0)
    with pytest.raises(ValueError, match="overlap"):
        chunk_pages(pages, strategy="fixed", max_tokens=100, overlap=100)
    with pytest.raises(ValueError, match="overlap"):
        chunk_pages(pages, strategy="fixed", max_tokens=100, overlap=-1)
