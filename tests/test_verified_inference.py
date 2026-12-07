import json

import pytest

from scripts.run_verified_inference import is_rejected_lazy_mask, main, needs_retry, select_best_candidate
from src.prompts import build_messages, build_retry_messages


@pytest.fixture
def case():
    cells = {"A1": {"t": "n", "v": 2}, "A2": {"t": "n", "v": 4}}
    return dict(id="broken", target="B1", question="Average the numbers.", bad="=AVG(A1:A2)",
                table={"sheets": {"Sheet1": {"cells": cells}}}, gold="private-gold",
                explanation="private-explanation", error="private-category")


@pytest.mark.parametrize("status,error,hints", [
    ("excel_error", "#NAME?", ["#NAME?", "observed detail", "AVERAGE", "AVG/AVE", "SUM", "ADD", "PI()", "MULTIPLY", "quote", "header", "never wrap"]),
    ("excel_error", "#REF!", ["#REF!", "observed detail", "return column", "valid cell references", "never wrap"]),
    ("excel_error", "#VALUE!", ["#VALUE!", "observed detail", "[text]", "SUMPRODUCT(r1,r2)", "IF(ISNUMBER(", "IFERROR(VALUE("]),
    ("excel_error", "#DIV/0!", ["#DIV/0!", "observed detail", 'IF(denom=0,"",num/denom)', 'IFERROR(num/denom,"")', "only the divisor"]),
    ("excel_error", "#N/A", ["#N/A", "observed detail", "lookup key", 'IFERROR(...,"")', "genuinely absent"]),
    ("unsupported", None, ["XLOOKUP", "standard Excel functions"]),
    ("invalid_formula", None, ["did not contain a valid Excel formula", "Excel syntax"]),
])
def test_retry_feedback(case, status, error, hints):
    result = dict(status=status, error_type=error, detail="observed detail",
                  unsupported=["XLOOKUP"] if status == "unsupported" else [], gold="private-result")
    first = None if status == "invalid_formula" else "=A1+A2"
    msgs = build_retry_messages(case, first, result)
    assert msgs[:-2] == build_messages(case, mode="repair")
    assert msgs[-2] == {"role": "assistant", "content": first or "(no valid formula)"}
    assert msgs[-1]["role"] == "user"
    feedback = msgs[-1]["content"]
    assert all(fragment in feedback for fragment in hints)
    assert feedback.endswith("Output ONLY the corrected single Excel formula starting with '=', with no explanation.")
    assert "private-" not in json.dumps(msgs)


def test_retry_statuses():
    for status in ("excel_error", "parse_error", "invalid_formula", "unsupported", "timeout"):
        assert needs_retry("=1", {"status": status})
    for status in ("ok", "load_error", "unsupported_workbook", "engine_unavailable", "blocked"):
        assert not needs_retry("=1", {"status": status})
    assert needs_retry(None, {"status": "load_error"})


@pytest.mark.parametrize("result", [
    {"status": "excel_error", "error_type": "#NAME?"},
    {"status": "excel_error", "error_type": "#REF!"},
    {"status": "parse_error"},
])
def test_new_error_masks(result):
    assert is_rejected_lazy_mask(result, "=A1", "=iferror(A1,0)")
    assert is_rejected_lazy_mask(result, "=IFERROR(A1,0)", "=IFNA(A1,0)")
    assert is_rejected_lazy_mask(result, "=IFERROR(A1,0)", '=IFERROR(IFERROR(A1,0),"")')
    assert not is_rejected_lazy_mask(result, "=ifna(A1,0)", "=IFNA(B1,0)")
    assert not is_rejected_lazy_mask(result, "=A1", '="IFERROR("')


def test_division_masks():
    result = {"status": "excel_error", "error_type": "#DIV/0!"}
    for guard in ("IFERROR(B1,1)", "IFNA(B1,1)", "IF(B1=0,1,B1)"):
        assert is_rejected_lazy_mask(result, "=A1/B1", f"=A1 / ({guard})")
    assert not is_rejected_lazy_mask(result, "=A1/B1", '=IFERROR(A1/B1,"")')


def test_select_tier_then_votes_then_order():
    result = {"status": "excel_error", "error_type": "#NAME?"}
    candidates = [(f"=A{i}", {"status": "ok", "value": v})
                  for i, v in enumerate(["", "", "", True, 1, 1.0000000001, 2, 2], 1)]
    assert select_best_candidate("=BAD", None, result, candidates) == (*candidates[4], 4)
    assert select_best_candidate("=BAD", None, result, candidates[:2]) == (*candidates[0], 0)
    assert select_best_candidate("=BAD", None, result, candidates[3:7]) == (*candidates[4], 1)


def test_select_fallback():
    result = {"status": "excel_error", "error_type": "#REF!"}
    first = "=A1"
    candidates = [(None, result), ("=A2", result), (" A1 ", {"status": "ok", "value": 1}),
                  ("=IFERROR(A1,0)", {"status": "ok", "value": 0})]
    assert select_best_candidate(first, first, result, candidates) == (first, result, -1)


def test_prepare_then_finalize(tmp_path, case):
    def write(name, rows):
        path = tmp_path / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def read(path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    ok = dict(case, id="ok")
    masked = dict(case, id="masked")
    good = "=AVERAGE(A1:A2)"
    lazy = '=IFERROR(AVG(A1:A2),"")'
    cases = write("cases.jsonl", [case, ok, masked])
    preds = write("pass1.jsonl", [{"id": c["id"], "formula": good if c == ok else c["bad"]}
                                  for c in (masked, case, ok)])
    common = ["--cases", str(cases), "--pass1-preds", str(preds), "--workers", "2"]
    retry = tmp_path / "retry.jsonl"
    main(["prepare-retries", *common, "--out", str(retry)])
    failing = read(retry)
    assert [row["id"] for row in failing] == ["broken", "masked"]
    assert failing[0] == dict(case, attempt1_formula=case["bad"], attempt1_exec=failing[0]["attempt1_exec"])
    assert failing[0]["attempt1_exec"]["error_type"] == "#NAME?"

    candidates = write("candidates.jsonl", [
        {"id": "masked", "candidates": [lazy]}, {"id": "ok", "candidates": ["=99"]},
        {"id": "broken", "candidates": [lazy, good]},
    ])
    final = tmp_path / "final.jsonl"
    main(["finalize", *common, "--retry-candidates", str(candidates), "--out", str(final)])
    assert read(final) == [{"id": "broken", "formula": good}, {"id": "ok", "formula": good},
                           {"id": "masked", "formula": case["bad"]}]
    details = read(final.with_suffix(".details.jsonl"))
    assert [r["winning_index"] for r in details] == [1, -1, -1]
    assert details[0]["execution"]["value"] == 3
    assert details[2]["candidates"][0][1]["status"] == "ok"
    assert json.loads(final.with_suffix(".meta.json").read_text()) == dict(
        cases_total=3, pass1_ok=1, retried_count=2, repaired_to_ok_count=1, kept_attempt1_count=1,
        rejected_lazy_mask_count=2,
    )
