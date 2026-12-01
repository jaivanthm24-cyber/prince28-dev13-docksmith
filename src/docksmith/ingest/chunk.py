"""Turn parsed document pages into retrieval-sized chunks.

Two strategies live here so we can measure and compare them on the same corpus:
- fixed: sliding window of `max_tokens` with `overlap` tokens carried across boundaries.
- structure: section-by-section packing on heading paths, keeping tables and code whole
  up to 3x the limit, splitting giant tables with repeated headers, splitting long lists
  between items and long paragraphs between sentences, and building small-to-big parents.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import groupby
from typing import Protocol

from docksmith.ingest.parse import FENCE, HEADING, heading_title
from docksmith.llm.gateway import estimate_tokens

STRATEGIES = ("fixed", "structure")

_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[\"'`(\[A-Z0-9#*-])")


class PageLike(Protocol):
    page_no: int
    text: str
    headings: list[str]


@dataclass
class ChunkPiece:
    """One chunk (or parent chunk) ready to store in the database."""

    text: str
    page_no: int
    page_end: int
    headings: list[str]
    tokens: int
    sha256: str
    kind: str = "chunk"  # "chunk" or "parent"
    parent_group: int | None = None


@dataclass
class _Block:
    kind: str  # heading, code, table, list, paragraph
    text: str
    page_no: int
    page_end: int
    headings: list[str] = field(default_factory=list)


@dataclass
class _Span:
    text: str
    page_no: int
    headings: list[str]


def sha256_text(text: str) -> str:
    """Stable SHA-256 hex digest of chunk text (reused by embedding cache)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_piece(
    text: str,
    page_no: int,
    page_end: int,
    headings: Sequence[str],
    *,
    kind: str = "chunk",
    parent_group: int | None = None,
) -> ChunkPiece:
    cleaned = text.strip()
    return ChunkPiece(
        text=cleaned,
        page_no=page_no,
        page_end=max(page_no, page_end),
        headings=list(headings),
        tokens=estimate_tokens(cleaned),
        sha256=sha256_text(cleaned),
        kind=kind,
        parent_group=parent_group,
    )


def _split_long_token(token: str, max_chars: int) -> list[str]:
    return [token[i : i + max_chars] for i in range(0, len(token), max_chars)]


def _fixed_chunks(pages: Sequence[PageLike], max_tokens: int, overlap: int) -> list[ChunkPiece]:
    """Cut pages into fixed token windows with configurable overlap without losing text."""
    max_chars = max_tokens * 4
    overlap_chars = overlap * 4
    spans: list[_Span] = []
    path: list[str] = []
    in_code = False

    for page in pages:
        if not in_code and page.headings:
            path = list(page.headings)
        if not page.text or not page.text.strip():
            continue
        active_headings = list(path)
        for match in re.finditer(r"\S+\s*", page.text):
            piece = match.group(0)
            if len(piece) > max_chars:
                for sub in _split_long_token(piece, max_chars):
                    spans.append(_Span(sub, page.page_no, active_headings))
            else:
                spans.append(_Span(piece, page.page_no, active_headings))
        # Advance section state across page lines for subsequent pages.
        for line in page.text.splitlines():
            if FENCE.match(line):
                in_code = not in_code
            elif not in_code and (m := HEADING.match(line)):
                path = path[: len(m.group(1)) - 1] + [heading_title(m.group(2))]

    if not spans:
        return []

    pieces: list[ChunkPiece] = []
    start = 0
    total = len(spans)
    while start < total:
        char_count = 0
        end = start
        while end < total:
            piece_len = len(spans[end].text)
            if end > start and char_count + piece_len > max_chars:
                break
            char_count += piece_len
            end += 1

        raw = "".join(spans[k].text for k in range(start, end)).strip()
        if raw:
            pieces.append(
                _make_piece(
                    raw,
                    spans[start].page_no,
                    spans[end - 1].page_no,
                    spans[start].headings,
                )
            )

        if end >= total:
            break

        # Step backward from `end` so the next chunk overlaps by ~`overlap` tokens.
        back_chars = 0
        next_start = end
        while next_start > start + 1 and back_chars < overlap_chars:
            next_start -= 1
            back_chars += len(spans[next_start].text)
        start = max(start + 1, next_start)

    return pieces


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    return "|" in lines[idx] and bool(_TABLE_SEP.match(lines[idx + 1]))


def _to_blocks(pages: Sequence[PageLike]) -> list[_Block]:
    """Parse sorted pages into structural Markdown blocks while tracking section paths."""
    blocks: list[_Block] = []
    path: list[str] = []

    line_stream: list[tuple[int, str]] = []
    for index, page in enumerate(pages):
        if index == 0 and page.headings:
            path = list(page.headings)
        for line in page.text.splitlines():
            line_stream.append((page.page_no, line))

    lines = [line for _, line in line_stream]
    page_nos = [pno for pno, _ in line_stream]
    n = len(lines)
    i = 0

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        # 1. Fenced code block
        if FENCE.match(line):
            fence_char = line.lstrip()[0]
            fence_len = len(line.lstrip()) - len(line.lstrip().lstrip(fence_char))
            start_page = page_nos[i]
            buf = [line]
            i += 1
            while i < n:
                buf.append(lines[i])
                stripped = lines[i].lstrip()
                if stripped.startswith(fence_char * fence_len) and not stripped[fence_len:].strip():
                    i += 1
                    break
                i += 1
            end_page = page_nos[min(i - 1, n - 1)]
            blocks.append(_Block("code", "\n".join(buf), start_page, end_page, list(path)))
            continue

        # 2. Markdown heading
        if m := HEADING.match(line):
            level = len(m.group(1))
            title = heading_title(m.group(2))
            path = path[: level - 1] + [title]
            blocks.append(_Block("heading", line.strip(), page_nos[i], page_nos[i], list(path)))
            i += 1
            continue

        # 3. Markdown table (header + |---| + body rows)
        if _is_table_start(lines, i):
            start_page = page_nos[i]
            buf = [lines[i], lines[i + 1]]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                if HEADING.match(lines[i]) or FENCE.match(lines[i]):
                    break
                buf.append(lines[i])
                i += 1
            end_page = page_nos[i - 1]
            blocks.append(_Block("table", "\n".join(buf), start_page, end_page, list(path)))
            continue

        # 4. List block
        if _LIST_ITEM.match(line):
            start_page = page_nos[i]
            buf = [line]
            i += 1
            while i < n:
                cur = lines[i]
                if not cur.strip():
                    # Keep blank line inside list if the next non-blank line continues the list.
                    if i + 1 < n and _LIST_ITEM.match(lines[i + 1]):
                        buf.append(cur)
                        i += 1
                        continue
                    break
                if HEADING.match(cur) or FENCE.match(cur) or _is_table_start(lines, i):
                    break
                if _LIST_ITEM.match(cur) or cur.startswith(("  ", "\t")):
                    buf.append(cur)
                    i += 1
                else:
                    break
            end_page = page_nos[i - 1]
            blocks.append(_Block("list", "\n".join(buf), start_page, end_page, list(path)))
            continue

        # 5. Paragraph block
        start_page = page_nos[i]
        buf = [line]
        i += 1
        while i < n:
            cur = lines[i]
            if (
                not cur.strip()
                or HEADING.match(cur)
                or FENCE.match(cur)
                or _is_table_start(lines, i)
                or _LIST_ITEM.match(cur)
            ):
                break
            buf.append(cur)
            i += 1
        end_page = page_nos[i - 1]
        blocks.append(_Block("paragraph", "\n".join(buf), start_page, end_page, list(path)))

    return blocks


def _split_words(text: str, max_tokens: int) -> list[str]:
    max_chars = max_tokens * 4
    parts: list[str] = []
    cur = ""
    for word in text.split():
        if len(word) > max_chars:
            if cur:
                parts.append(cur)
                cur = ""
            parts.extend(_split_long_token(word, max_chars))
            continue
        candidate = f"{cur} {word}" if cur else word
        if cur and estimate_tokens(candidate) > max_tokens:
            parts.append(cur)
            cur = word
        else:
            cur = candidate
    if cur:
        parts.append(cur)
    return parts


def _split_paragraph(text: str, max_tokens: int) -> list[str]:
    if estimate_tokens(text) <= max_tokens:
        return [text]
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    if len(sentences) <= 1:
        return _split_words(text, max_tokens)

    parts: list[str] = []
    cur = ""
    for sent in sentences:
        if estimate_tokens(sent) > max_tokens:
            if cur:
                parts.append(cur)
                cur = ""
            parts.extend(_split_words(sent, max_tokens))
            continue
        candidate = f"{cur} {sent}" if cur else sent
        if cur and estimate_tokens(candidate) > max_tokens:
            parts.append(cur)
            cur = sent
        else:
            cur = candidate
    if cur:
        parts.append(cur)
    return parts


def _split_list(text: str, max_tokens: int) -> list[str]:
    if estimate_tokens(text) <= max_tokens:
        return [text]
    items: list[str] = []
    for line in text.splitlines():
        if _LIST_ITEM.match(line):
            items.append(line)
        elif items:
            items[-1] = f"{items[-1]}\n{line}"
        else:
            items.append(line)

    parts: list[str] = []
    cur: list[str] = []
    for item in items:
        if estimate_tokens(item) > max_tokens:
            if cur:
                parts.append("\n".join(cur))
                cur = []
            parts.extend(_split_paragraph(item, max_tokens))
            continue
        candidate = "\n".join([*cur, item])
        if cur and estimate_tokens(candidate) > max_tokens:
            parts.append("\n".join(cur))
            cur = [item]
        else:
            cur.append(item)
    if cur:
        parts.append("\n".join(cur))
    return parts


def _split_table(text: str, max_tokens: int) -> list[str]:
    """Keep table header+separator intact in every piece when a giant table exceeds 3x limit."""
    limit = max_tokens * 3
    if estimate_tokens(text) <= limit:
        return [text]
    lines = text.splitlines()
    if len(lines) <= 3:
        return [text]
    header = lines[:2]
    rows = lines[2:]

    parts: list[str] = []
    cur = list(header)
    for row in rows:
        candidate = "\n".join([*cur, row])
        if len(cur) > 2 and estimate_tokens(candidate) > max_tokens:
            parts.append("\n".join(cur))
            cur = [*header, row]
        else:
            cur.append(row)
    if len(cur) > 2 or not parts:
        parts.append("\n".join(cur))
    return parts


def _split_code(text: str, max_tokens: int) -> list[str]:
    """Keep code blocks whole up to 3x limit; split between lines preserving fences."""
    limit = max_tokens * 3
    if estimate_tokens(text) <= limit:
        return [text]
    lines = text.splitlines()
    if len(lines) <= 2:
        return [text]
    open_fence = lines[0]
    close_fence = lines[-1] if FENCE.match(lines[-1]) else open_fence[:3]
    body = lines[1:-1] if FENCE.match(lines[-1]) else lines[1:]

    parts: list[str] = []
    cur: list[str] = []
    for line in body:
        candidate = "\n".join([open_fence, *cur, line, close_fence])
        if cur and estimate_tokens(candidate) > max_tokens:
            parts.append("\n".join([open_fence, *cur, close_fence]))
            cur = [line]
        else:
            cur.append(line)
    if cur or not parts:
        parts.append("\n".join([open_fence, *cur, close_fence]))
    return parts


def _split_oversized(block: _Block, max_tokens: int) -> list[str]:
    if block.kind == "table":
        return _split_table(block.text, max_tokens)
    if block.kind == "code":
        return _split_code(block.text, max_tokens)
    if block.kind == "list":
        return _split_list(block.text, max_tokens)
    return _split_paragraph(block.text, max_tokens)


def _merge_tiny(units: list[_Block], max_tokens: int) -> list[_Block]:
    """Merge tiny fragments inside the same section into neighboring units."""
    if len(units) <= 1:
        return units
    tiny_limit = max(40, max_tokens // 8)
    merge_cap = int(max_tokens * 1.15)
    out = list(units)
    changed = True
    while changed and len(out) > 1:
        changed = False
        for i, unit in enumerate(out):
            if estimate_tokens(unit.text) >= tiny_limit:
                continue
            can_prev = i > 0 and estimate_tokens(f"{out[i - 1].text}\n\n{unit.text}") <= merge_cap
            can_next = (
                i + 1 < len(out)
                and estimate_tokens(f"{unit.text}\n\n{out[i + 1].text}") <= merge_cap
            )
            if can_prev:
                prev = out[i - 1]
                out[i - 1] = _Block(
                    prev.kind,
                    f"{prev.text}\n\n{unit.text}",
                    min(prev.page_no, unit.page_no),
                    max(prev.page_end, unit.page_end),
                    prev.headings,
                )
                out.pop(i)
                changed = True
                break
            if can_next:
                nxt = out[i + 1]
                out[i + 1] = _Block(
                    nxt.kind,
                    f"{unit.text}\n\n{nxt.text}",
                    min(unit.page_no, nxt.page_no),
                    max(unit.page_end, nxt.page_end),
                    nxt.headings,
                )
                out.pop(i)
                changed = True
                break
    return out


def _pack_section(blocks: list[_Block], max_tokens: int) -> list[_Block]:
    """Pack structural blocks of one section path into bounded units."""
    units: list[_Block] = []
    cur_text = ""
    cur_start = blocks[0].page_no
    cur_end = blocks[0].page_end
    headings = blocks[0].headings

    def flush() -> None:
        nonlocal cur_text, cur_start, cur_end
        if cur_text.strip():
            units.append(_Block("unit", cur_text.strip(), cur_start, cur_end, headings))
        cur_text = ""

    pending_heading: _Block | None = None

    for block in blocks:
        if block.kind == "heading":
            # Keep heading attached to what follows rather than ending the previous chunk.
            pending_heading = (
                block
                if pending_heading is None
                else _Block(
                    "heading",
                    f"{pending_heading.text}\n{block.text}",
                    pending_heading.page_no,
                    block.page_end,
                    block.headings,
                )
            )
            continue

        heading_prefix = ""
        block_start = block.page_no
        if pending_heading is not None:
            heading_prefix = f"{pending_heading.text}\n\n"
            block_start = min(pending_heading.page_no, block.page_no)
            pending_heading = None

        combined_block = f"{heading_prefix}{block.text}"
        candidate = f"{cur_text}\n\n{combined_block}" if cur_text else combined_block
        if cur_text and estimate_tokens(candidate) <= max_tokens:
            cur_text = candidate
            cur_start = min(cur_start, block_start)
            cur_end = max(cur_end, block.page_end)
            continue

        flush()
        pieces = _split_oversized(block, max_tokens)
        if heading_prefix:
            pieces[0] = f"{heading_prefix}{pieces[0]}"
        if len(pieces) == 1:
            cur_text = pieces[0]
            cur_start = block_start
            cur_end = block.page_end
        else:
            for idx, piece_text in enumerate(pieces[:-1]):
                p_start = block_start if idx == 0 else block.page_no
                units.append(_Block("unit", piece_text, p_start, block.page_end, headings))
            cur_text = pieces[-1]
            cur_start = block.page_no
            cur_end = block.page_end

    if pending_heading is not None:
        candidate = f"{cur_text}\n\n{pending_heading.text}" if cur_text else pending_heading.text
        if cur_text and estimate_tokens(candidate) <= max_tokens:
            cur_text = candidate
            cur_end = max(cur_end, pending_heading.page_end)
        else:
            flush()
            cur_text = pending_heading.text
            cur_start = pending_heading.page_no
            cur_end = pending_heading.page_end

    flush()
    return _merge_tiny(units, max_tokens)


def _attach_parents(
    section_units: list[_Block],
    max_tokens: int,
    next_parent_id: int,
) -> tuple[list[ChunkPiece], list[ChunkPiece], int]:
    """Group neighbouring section units into parent chunks (up to 3x max_tokens)."""
    parent_limit = max(1200, max_tokens * 3)
    leaves: list[ChunkPiece] = []
    parents: list[ChunkPiece] = []

    groups: list[list[_Block]] = []
    cur: list[_Block] = []
    for unit in section_units:
        joined = "\n\n".join([*(u.text for u in cur), unit.text])
        if cur and estimate_tokens(joined) > parent_limit:
            groups.append(cur)
            cur = [unit]
        else:
            cur.append(unit)
    if cur:
        groups.append(cur)

    for grp in groups:
        if len(grp) >= 2:
            p_idx = next_parent_id
            next_parent_id += 1
            parent_text = "\n\n".join(u.text for u in grp)
            parents.append(
                _make_piece(
                    parent_text,
                    min(u.page_no for u in grp),
                    max(u.page_end for u in grp),
                    grp[0].headings,
                    kind="parent",
                )
            )
            for u in grp:
                leaves.append(
                    _make_piece(u.text, u.page_no, u.page_end, u.headings, parent_group=p_idx)
                )
        else:
            for u in grp:
                leaves.append(_make_piece(u.text, u.page_no, u.page_end, u.headings))

    return leaves, parents, next_parent_id


def _structure_chunks(pages: Sequence[PageLike], max_tokens: int) -> list[ChunkPiece]:
    """Chunk pages along section headings, tables, code blocks, lists, and sentences."""
    blocks = _to_blocks(pages)
    if not blocks:
        return []

    leaves: list[ChunkPiece] = []
    parents: list[ChunkPiece] = []
    carried_headings: list[_Block] = []
    next_parent_id = 0

    for _, group_iter in groupby(blocks, key=lambda b: tuple(b.headings)):
        group = list(group_iter)
        if carried_headings:
            group = [*carried_headings, *group]
            carried_headings = []
        if all(b.kind == "heading" for b in group):
            carried_headings = group
            continue

        units = _pack_section(group, max_tokens)
        sec_leaves, sec_parents, next_parent_id = _attach_parents(units, max_tokens, next_parent_id)
        leaves.extend(sec_leaves)
        parents.extend(sec_parents)

    if carried_headings:
        units = _pack_section(carried_headings, max_tokens)
        for u in units:
            leaves.append(_make_piece(u.text, u.page_no, u.page_end, u.headings))

    return [*leaves, *parents]


def chunk_pages(
    pages: Sequence[PageLike],
    strategy: str = "structure",
    max_tokens: int = 400,
    overlap: int = 60,
) -> list[ChunkPiece]:
    """Chunk sorted document pages under the chosen strategy (`fixed` or `structure`)."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown chunking strategy {strategy!r}; choose from {STRATEGIES}")
    if max_tokens <= 0:
        raise ValueError(f"max_tokens must be positive, got {max_tokens}")
    if overlap < 0 or overlap >= max_tokens:
        raise ValueError(f"overlap must satisfy 0 <= overlap < max_tokens, got {overlap}")

    ordered = sorted(pages, key=lambda p: p.page_no)
    if strategy == "fixed":
        return _fixed_chunks(ordered, max_tokens, overlap)
    return _structure_chunks(ordered, max_tokens)
