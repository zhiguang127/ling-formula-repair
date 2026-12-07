import json
from copy import deepcopy

import pytest
from openpyxl import Workbook
from src.dataset_loader import FEASIBILITY, forep_records, nl_records, nl_table, strata
from src.formula_executor import execute_formula
from evaluation.metrics import same_value, score

TABLE = {
    "sheets": {
        "Sheet1": {
            "cells": {
                "A1": {"t": "n", "v": 3},
                "A2": {"t": "n", "v": 7},
                "B1": {"t": "s", "v": "=1+2"},
                "C1": {"t": "e", "v": "#N/A"},
            }
        }
    }
}


def test_raw_loaders():
    records = list(forep_records())
    assert len(records) == 618
    assert len({r["id"] for r in strata(records, 50, 20261124)}) == 50
    from collections import Counter

    assert set(Counter(r["error"] for r in strata(records, 50, 20261124)).values()) == {
        10
    }
    grid = nl_table(nl_records("train")[0])["sheets"]["Sheet1"]["cells"]
    assert grid["A1"]["v"] == "Games" and grid["A2"]["t"] == "n"
    assert grid["A2"]["v"] == "7"


@pytest.mark.parametrize(
    ("formula", "status", "value", "error"),
    [
        ("=SUM(A1:A2)", "ok", 10, None),
        ("=IF(FALSE,0,TRUE)", "ok", True, None),
        ('="#N/A"', "ok", "#N/A", None),
        ("=C1", "excel_error", None, "#N/A"),
        ("=B1", "ok", "=1+2", None),
        ("=A1/0", "excel_error", None, "#DIV/0!"),
        ("=SUMM(A1:A2)", "excel_error", None, "#NAME?"),
        ("=CHOOSECOLS(A1:A2,1)", "unsupported", None, None),
        ("=FILTER(A1:A2,A1:A2>0)", "ok", [[3], [7]], None),
        ("=FILTER(A1:A2,A1:A2>10)", "unsupported", None, "#N/A"),
        ("=_xlfn._xlws.FILTER(A1:A2,A1:A2<5)", "ok", 3, None),
        ('=HYPERLINK("about:blank")', "blocked", None, None),
    ],
)
def test_typed_execution(formula, status, value, error):
    r = execute_formula(TABLE, "E3", formula)
    assert (r.status, r.error_type) == (status, error), r
    assert same_value(r.value, value)


def test_input_isolation_and_protected_context():
    t = deepcopy(TABLE)
    assert execute_formula(t, "A1", "=99").value == 99
    assert execute_formula(t, "D1", "=A1").value == 3
    assert t == TABLE
    t["sheets"]["Sheet1"]["cells"]["Z9"] = {"t": "f", "v": '=HYPERLINK("about:blank")'}
    assert execute_formula(t, "D1", "=42").status == "blocked"
    assert execute_formula(TABLE, "D1", "=1", timeout=0.001).status == "timeout"


def test_xlsx_recalc_without_cache_or_mutation(tmp_path):
    path = tmp_path / "source.xlsx"
    book = Workbook()
    ws = book.active
    ws.title = "Unit cost"
    ws["A1"] = 3
    ws["A2"] = "=A1*2"
    book.create_sheet("Summary")
    book.save(path)
    initial = path.read_bytes()
    answer = execute_formula(path, "Summary!C3", "='Unit cost'!A2+1")
    assert (answer.status, answer.value) == ("ok", 7), answer
    assert initial == path.read_bytes()
    ws["B1"].hyperlink = "https://example.invalid/"
    book.save(path)
    assert execute_formula(path, "B1", "=1").status == "blocked"
    assert (
        execute_formula(tmp_path / "missing.xlsm", "A1", "=1").status
        == "unsupported_workbook"
    )
    assert (
        execute_formula("//example.invalid/share/book.xlsx", "A1", "=1").status
        == "blocked"
    )


def test_metrics_distinguish_types_shapes_and_denominators():
    assert not same_value(False, 0)
    assert not same_value("", None)
    assert not same_value("3", 3)
    assert not same_value([[1, 2]], [[1], [2]])
    assert same_value(1 / 3, 0.33333333334)

    def ok(v):
        return {"status": "ok", "value": v}

    runs = [
        {"gold": ok(1), "pred": ok(1)},
        {"gold": ok(2), "pred": ok(2)},
        {"gold": ok(3), "pred": ok(2)},
    ]
    rows = [
        dict(
            prediction="=MIN(A1:A3)",
            reference="=MAX(A1:A3)",
            runs=runs,
            error="silent_aggregate",
        )
    ]
    m = score(rows)
    assert m["execution_accuracy"]["rate"] == 1
    assert m["multi_test_execution_accuracy"]["rate"] == 0
    assert m["exact_match"]["rate"] == 0
    short = deepcopy(rows)
    short[0]["runs"] = runs[:1]
    assert score(short)["multi_test_execution_accuracy"]["rate"] is None


def test_shared_verified_and_silent_evidence():
    if not (FEASIBILITY / "silent_pilot.json").exists():
        pytest.skip("Regenerate pilot artifacts to check saved evidence")
    rows = json.loads((FEASIBILITY / "silent_pilot.json").read_bytes())["rows"]
    assert all(
        all(t["pred"]["status"] == t["gold"]["status"] == "ok" for t in r["runs"])
        for r in rows
    )
    assert score(rows)["multi_test_execution_accuracy"]["n"] == 0


def test_unsupported_prediction_stays_unresolved():
    row = dict(
        prediction="=LET(q,1,q)",
        reference="=1",
        error="silent_range",
        runs=[
            {"gold": {"status": "ok", "value": 1}, "pred": {"status": "unsupported"}}
        ],
    )
    m = score([row])
    assert m["execution_accuracy"]["d"] == 0
    assert m["unevaluated_predictions"] == 1
    assert m["fixed_panel_accuracy_upper_bound"]["rate"] == 1
    assert m["fixed_panel_accuracy_lower_bound"]["rate"] == 0
