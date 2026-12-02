"""Evaluation set loader and ranking metrics (Hit@k and MRR) for retrieval."""

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Case:
    """One retrieval evaluation question with expected (document, page) locations."""

    q: str
    expect: list[dict] = field(default_factory=list)

    @property
    def answerable(self) -> bool:
        return bool(self.expect)


def load_cases(path: Path) -> list[Case]:
    """Read eval JSONL, skipping empty lines and unfinished TODO entries."""
    cases: list[Case] = []
    if not path.exists():
        return cases
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or "TODO" in raw:
            continue
        item = json.loads(raw)
        cases.append(Case(q=item["q"], expect=item.get("expect", [])))
    return cases


def _matches(exp: dict, row: dict) -> bool:
    needle = (exp.get("doc") or "").lower()
    if not needle:
        return False
    haystacks = (
        (row.get("document") or "").lower(),
        (row.get("url") or "").lower(),
        (row.get("path") or "").lower(),
    )
    if not any(needle in h for h in haystacks):
        return False
    page = exp.get("page")
    if page is None:
        return True
    pno = row.get("page_no") or 1
    pend = row.get("page_end") or pno
    return pno <= page <= pend


def first_hit(case: Case, results: list[dict]) -> int | None:
    """1-based rank of the first retrieved chunk matching any expected answer, or None."""
    for idx, row in enumerate(results, start=1):
        if any(_matches(exp, row) for exp in case.expect):
            return idx
    return None


def summarise(ranks: list[int | None], k: int) -> dict[str, float]:
    """Compute Hit@k and Mean Reciprocal Rank over answerable cases."""
    if not ranks:
        return {"hit": 0.0, "mrr": 0.0}
    hits = sum(1 for r in ranks if r is not None and r <= k)
    rr = sum((1.0 / r) if r else 0.0 for r in ranks)
    return {"hit": hits / len(ranks), "mrr": rr / len(ranks)}
