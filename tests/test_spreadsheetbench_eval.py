"""Tests for SpreadsheetBench v1 OOD evaluation builder and frozen JSONL invariants."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts.build_spreadsheetbench_eval import (
    clean_formula,
    format_target,
    parse_target,
    visible_gold_in_table,
)
from src.dataset_loader import BENCHMARKS, load_table
from src.prompts import build_messages


def test_parse_and_format_target():
    assert parse_target("B7", "Sheet1") == ("Sheet1", "B7", 1, True)
    assert parse_target("D2:D10", "Sheet1") == ("Sheet1", "D2", 9, False)
    assert parse_target("'Total (2)'!K40", None) == ("Total (2)", "K40", 1, True)
    assert format_target("Sheet1", "B7") == "Sheet1!B7"
    assert format_target("Total (2)", "K40") == "'Total (2)'!K40"
    assert format_target("Bob's Sheet", "A1") == "'Bob''s Sheet'!A1"


def test_clean_formula_strips_xlfn_prefixes():
    assert clean_formula("=_xlfn.MAXIFS(B2:B10,A2:A10,1)") == "=MAXIFS(B2:B10,A2:A10,1)"
    assert clean_formula('_xlws.FILTER(A2:A5,B2:B5>0)') == "=FILTER(A2:A5,B2:B5>0)"
    # Must preserve literal strings untouched.
    assert clean_formula('=IF(A1="_xlfn.foo",1,0)') == '=IF(A1="_xlfn.foo",1,0)'


@pytest.mark.parametrize(
    "filename,expected_min",
    [
        ("ssb_v1_repair.jsonl", 50),
        ("ssb_v1_gen_noerror.jsonl", 150),
    ],
)
def test_frozen_spreadsheetbench_panels_invariants(filename: str, expected_min: int):
    path = BENCHMARKS / filename
    if not path.exists():
        pytest.skip(f"{filename} not built yet")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) >= expected_min
    ids = {r["id"] for r in rows}
    assert len(ids) == len(rows)

    for r in rows:
        assert len(r["variants"]) >= 2, f"{r['id']} must have >=2 variant tables for multi-test"
        # All 3 workbooks must be distinct
        hashes = [
            hashlib.sha256(json.dumps(load_table(t), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            for t in [r["table"], *r["variants"]]
        ]
        assert len(set(hashes)) == len(hashes), f"Duplicate workbook in {r['id']}"
        assert not visible_gold_in_table(r["table"], r["gold"]), f"Visible gold in {r['id']}"
        assert "_xlfn." not in r["gold"].lower()
        assert "_xlfn." not in r["bad"].lower()
        msgs_rep = build_messages(r, mode="repair")
        msgs_reg = build_messages(r, mode="regenerate")
        assert sum(len(m["content"]) for m in msgs_rep) <= 16000
        assert len(msgs_reg) == 2
