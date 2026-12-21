"""Unit tests for retrieval evaluation dataset loading and scoring metrics."""

import json

from docksmith.retrieval.evalset import Case, first_hit, load_cases, summarise


def test_load_cases_skips_todo_and_parses_answerable(tmp_path):
    eval_file = tmp_path / "retrieval.jsonl"
    eval_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "q": "What is a multi-stage build?",
                        "expect": [{"doc": "multi-stage", "page": 1}],
                    }
                ),
                json.dumps({"q": "TODO question", "expect": [{"doc": "TODO", "page": 1}]}),
                "",
                json.dumps({"q": "What is our AWS bill?", "expect": []}),
            ]
        ),
        encoding="utf-8",
    )
    cases = load_cases(eval_file)
    assert len(cases) == 2
    assert cases[0].answerable is True
    assert cases[1].answerable is False


def test_first_hit_and_summarise():
    case = Case(q="CMD vs ENTRYPOINT", expect=[{"doc": "reference/dockerfile", "page": 14}])
    results = [
        {
            "document": "Other",
            "url": "https://docs.docker.com/other/",
            "path": "",
            "page_no": 1,
            "page_end": 1,
        },
        {
            "document": "Overview",
            "url": "https://docs.docker.com/reference/dockerfile/",
            "path": "",
            "page_no": 13,
            "page_end": 15,
        },
    ]
    assert first_hit(case, results) == 2
    assert first_hit(case, results[:1]) is None

    # Also verifies doc match without page constraint.
    whole_doc = Case(q="Optimize cache", expect=[{"doc": "cache/optimize"}])
    assert (
        first_hit(
            whole_doc,
            [
                {
                    "document": "Optimize",
                    "url": "https://docs.docker.com/build/cache/optimize/",
                    "path": "",
                    "page_no": 5,
                    "page_end": 6,
                }
            ],
        )
        == 1
    )

    stats = summarise([1, 2, None, 5], k=3)
    assert stats["hit"] == 0.5  # ranks 1 and 2 <= 3
    assert stats["mrr"] == (1.0 + 0.5 + 0.0 + 0.2) / 4
    assert summarise([], k=5) == {"hit": 0.0, "mrr": 0.0}


def test_real_retrieval_evalset_has_10_questions_and_one_unanswerable():
    from pathlib import Path

    cases = load_cases(Path("eval/retrieval_set.jsonl"))
    assert len(cases) == 10
    assert sum(1 for c in cases if c.answerable) == 9
    assert sum(1 for c in cases if not c.answerable) == 1
