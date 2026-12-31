"""Fast CPU unit tests for the Ling-3.0-tiny Excel Formula Repair recipe."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

RECIPE_DIR = Path(__file__).resolve().parents[1]
if str(RECIPE_DIR) not in sys.path:
    sys.path.insert(0, str(RECIPE_DIR))

import evaluate  # noqa: E402
import infer  # noqa: E402
import prompts  # noqa: E402
import sandbox  # noqa: E402


def test_node_permission_flag_dispatch(monkeypatch):
    sandbox.node_permission_flag.cache_clear()
    monkeypatch.setattr(sandbox.subprocess, "check_output", lambda *a, **k: "v22.13.0\n")
    assert sandbox.node_permission_flag("/usr/bin/node22") == "--permission"
    monkeypatch.setattr(sandbox.subprocess, "check_output", lambda *a, **k: "v20.18.1\n")
    assert sandbox.node_permission_flag("/usr/bin/node20") == "--experimental-permission"
    monkeypatch.setattr(sandbox.subprocess, "check_output", lambda *a, **k: "v18.20.0\n")
    with pytest.raises(sandbox.InputIssue):
        sandbox.node_permission_flag("/usr/bin/node18")
    sandbox.node_permission_flag.cache_clear()


def test_sandbox_execution_and_security_guards():
    tbl = {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
        "A1": {"t": "s", "v": "Item"}, "B1": {"t": "s", "v": "Price"}, "C1": {"t": "s", "v": "Qty"},
        "A2": {"t": "s", "v": "Apple"}, "B2": {"t": "n", "v": 1.5}, "C2": {"t": "n", "v": 10},
    }}}}
    with sandbox.FormulaExecutorPool(workers=2) as pool:
        assert pool.execute(tbl, "Z100", "=B2*C2").value == 15
        err = pool.execute(tbl, "Z100", '=B2*C2+"abc"')
        assert err.status == "excel_error" and err.error_type == "#VALUE!"
        assert pool.execute(tbl, "Z100", '=VLOOKUP("Apple", A2:B2, 2, FALSE)').value == 1.5
        assert pool.execute(tbl, "Z100", '=WEBSERVICE("https://example.com")').status == "blocked"
        assert pool.execute(tbl, "Z100", '=INDIRECT("B2")').status == "blocked"
        assert pool.execute(tbl, "Z100", "=RAND()").status == "unsupported"


def test_prompt_anti_leakage_type_annotations_and_extraction():
    silent_case = infer.DEMO_CASES[4]
    msgs = prompts.build_messages(silent_case, mode="repair")
    user_text = msgs[1]["content"]
    assert "silent_range" not in user_text
    assert silent_case["gold"] not in user_text
    assert "Observed Excel error: None" in user_text

    text_num_tbl = {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {"A1": {"t": "s", "v": "10"}}}}}
    assert '"10" [text]' in prompts.serialize_table(text_num_tbl)

    assert prompts.extract_formula("=B2*C2") == "=B2*C2"
    assert prompts.extract_formula("<think>reasoning</think>\n=SUM(A1:A3)") == "=SUM(A1:A3)"
    assert prompts.extract_formula("<think>truncated reasoning without close") is None
    assert prompts.extract_formula("```excel\n=AVERAGE(B2:B4)\n```") == "=AVERAGE(B2:B4)"


def test_lazy_mask_rejection_gate():
    assert infer.is_rejected_lazy_mask({"status": "excel_error", "error_type": "#DIV/0!"}, "=B2/C2", "=B2/IFERROR(C2,0)")
    assert not infer.is_rejected_lazy_mask({"status": "excel_error", "error_type": "#DIV/0!"}, "=B2/C2", '=IFERROR(B2/C2,"")')
    assert infer.is_rejected_lazy_mask({"status": "excel_error", "error_type": "#NAME?"}, "=AVG(B2:B4)", '=IFERROR(AVG(B2:B4),"")')
    assert not infer.is_rejected_lazy_mask({"status": "excel_error", "error_type": "#NAME?"}, "=AVG(B2:B4)", "=AVERAGE(B2:B4)")


def test_multi_test_catches_original_table_coincidence():
    case = infer.DEMO_CASES[4]
    bad_res = evaluate.evaluate_predictions([case], [{"id": case["id"], "formula": case["bad"]}], workers=1)
    assert bad_res["metrics"]["strict_execution_accuracy"]["rate"] == 1.0  # Coincides on original table!
    assert bad_res["metrics"]["multi_test_execution_accuracy"]["rate"] == 0.0  # Caught by counterfactual variants!

    gold_res = evaluate.evaluate_predictions([case], [{"id": case["id"], "formula": case["gold"]}], workers=1)
    assert gold_res["metrics"]["multi_test_execution_accuracy"]["rate"] == 1.0


def test_lenient_div0_metric_and_demo_dry_run():
    case = infer.DEMO_CASES[0]  # gold = IF(C2=0,"",B2/C2)
    zero_fallback = evaluate.evaluate_predictions([case], [{"id": case["id"], "formula": "=IF(C2=0,0,B2/C2)"}], workers=1)
    assert zero_fallback["metrics"]["strict_execution_accuracy"]["rate"] == 0.0
    assert zero_fallback["metrics"]["lenient_execution_accuracy"]["rate"] == 1.0
    infer.run_dry_run(infer.DEMO_CASES, workers=2)
